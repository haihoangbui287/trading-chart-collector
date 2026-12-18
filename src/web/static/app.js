/* Visual Realtime Trading Desk client: Heatmap + SVG Sparklines + Interactive Candle/Volume/RSI Canvas + Binance WS + SSE */

const state = {
  snapshot: null,
  selectedSymbol: null,
  selectedTf: "1H",
  assetDetail: null,
  livePrices: {},
  prevPrices: {},
  wsConnected: false,
  wsFuturesConnected: false,
  sseConnected: false,
  categoryFilter: "all",
  rankFilters: { hot: "all", gain: "all", lose: "all" },
  searchQuery: "",
  sortBy: "default",
  hoverCandleIdx: null,
  lastChartGeom: null,
  authEnabled: false,
  authUsername: null,
};

const BINANCE_STREAMS = {
  BTCUSDT: "BTC",
  ETHUSDT: "ETH",
  SOLUSDT: "SOL",
  BNBUSDT: "BNB",
};

// Binance USDⓈ-M Futures perpetual streams (fstream): XAU = XAUUSDT perp (matches the futures contract traded).
const BINANCE_FUTURES_STREAMS = {
  XAUUSDT: "XAU",
};

const WS_SPOT_SYMS = new Set(Object.values(BINANCE_STREAMS));
const WS_FUTURES_SYMS = new Set(Object.values(BINANCE_FUTURES_STREAMS));

function isWsLive(sym) {
  return (state.wsConnected && WS_SPOT_SYMS.has(sym)) || (state.wsFuturesConnected && WS_FUTURES_SYMS.has(sym));
}

const $ = (id) => document.getElementById(id);

function fmtNum(val, dec = 2) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  return Number(val).toLocaleString("en-US", {
    minimumFractionDigits: dec,
    maximumFractionDigits: dec,
  });
}

function fmtPct(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  const n = Number(val);
  return `${n >= 0 ? "+" : ""}${n.toFixed(2)}%`;
}

function fmtPrice(val, sym) {
  return fmtNum(val, sym === "FPT" ? 0 : 2);
}

function fmtCompactVol(val, isUsd = false) {
  if (val === null || val === undefined || Number.isNaN(Number(val)) || Number(val) <= 0) return "--";
  const n = Number(val);
  const pfx = isUsd ? "$" : "";
  if (n >= 1e9) return `${pfx}${(n / 1e9).toFixed(2)}B`;
  if (n >= 1e6) return `${pfx}${(n / 1e6).toFixed(1)}M`;
  if (n >= 1e3) return `${pfx}${(n / 1e3).toFixed(1)}K`;
  return `${pfx}${n.toFixed(0)}`;
}

function updateBrowserTabTitle(sym = state.selectedSymbol, priceOverride = null) {
  if (!sym) return;
  const sums = (state.snapshot && state.snapshot.summaries) || [];
  const info = sums.find((x) => x.symbol === sym) || (state.assetDetail && state.assetDetail.summary) || null;
  const price = priceOverride ?? state.livePrices[sym] ?? (info && info.current_price);
  if (price === null || price === undefined || Number.isNaN(Number(price))) {
    document.title = `${sym} — Trading Desk 24/7`;
    return;
  }
  const quote = (info && (info.category === "crypto" || sym === "XAU")) ? "USDT" : (info && info.currency) || (sym === "FPT" ? "VND" : "USD");
  document.title = `${fmtPrice(price, sym)} | ${sym === "XAU" ? "XAUUSDT" : sym}/${quote}`;
}

function clsSign(val) {
  if (val === null || val === undefined) return "";
  return Number(val) > 0 ? "pos" : Number(val) < 0 ? "neg" : "";
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function ratingBadge(rating) {
  const r = String(rating || "");
  if (r.includes("LONG")) return `<span class="badge badge-bull">${escapeHtml(r)}</span>`;
  if (r.includes("SHORT")) return `<span class="badge badge-bear">${escapeHtml(r)}</span>`;
  return `<span class="badge badge-amber">${escapeHtml(r || "NEUTRAL")}</span>`;
}

function stateBadge(mState) {
  const s = String(mState || "");
  if (!s) return "";
  const shortLabel = s.includes("OVERNIGHT") ? "23/5" : s;
  if (s.includes("24/7") || s === "REGULAR") return `<span class="badge badge-bull">${escapeHtml(shortLabel)}</span>`;
  if (s.includes("OVERNIGHT") || s === "PRE" || s === "POST") return `<span class="badge badge-accent">${escapeHtml(shortLabel)}</span>`;
  return `<span class="badge badge-neutral">${escapeHtml(shortLabel)}</span>`;
}

function scoreToneClass(score) {
  const n = Number(score || 0);
  if (n >= 5.5) return "tone-strong-bull";
  if (n >= 1.5) return "tone-mild-bull";
  if (n <= -5.5) return "tone-strong-bear";
  if (n <= -1.5) return "tone-mild-bear";
  return "tone-neutral";
}

const SPECIAL_AVATAR_STYLES = {
  BTC: "background:#f7931a;color:#181a20",
  ETH: "background:#627eea;color:#ffffff",
  SOL: "background:linear-gradient(135deg,#9945ff,#14f195);color:#0b0e11",
  BNB: "background:#f0b90b;color:#181a20",
  XAU: "",
  FPT: "background:#f37021;color:#ffffff",
};

const AVATAR_PALETTE = [
  "#2b6cb0", "#2f855a", "#6b46c1", "#b7791f",
  "#c53030", "#0987a0", "#4c51bf", "#975a16",
  "#2c7a7b", "#9b2c2c", "#3182ce", "#38a169",
];

function assetAvatarHtml(sym, category = "") {
  const s = String(sym || "").toUpperCase();
  if (s === "XAU" || category === "commodity") {
    return `<span class="asset-avatar gold-av" aria-hidden="true">Au</span>`;
  }
  const label = s.replace(/[^A-Z0-9]/g, "").slice(0, 3);
  if (SPECIAL_AVATAR_STYLES[s]) {
    return `<span class="asset-avatar" style="${SPECIAL_AVATAR_STYLES[s]}" aria-hidden="true">${escapeHtml(label)}</span>`;
  }
  let h = 0;
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
  const bg = AVATAR_PALETTE[h % AVATAR_PALETTE.length];
  return `<span class="asset-avatar" style="background:${bg}" aria-hidden="true">${escapeHtml(label)}</span>`;
}

function buildSparklineSvg(values, w = 72, h = 22) {
  if (!Array.isArray(values) || values.length < 2) {
    return `<svg viewBox="0 0 ${w} ${h}"></svg>`;
  }
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const step = w / (values.length - 1);
  const pts = values.map((v, i) => {
    const x = (i * step).toFixed(1);
    const y = (h - 2 - ((v - min) / span) * (h - 4)).toFixed(1);
    return `${x},${y}`;
  });
  const isUp = values[values.length - 1] >= values[0];
  const stroke = isUp ? "#0ecb81" : "#f6465d";
  const fill = isUp ? "rgba(14,203,129,0.14)" : "rgba(246,70,93,0.14)";
  const areaPts = `0,${h} ${pts.join(" ")} ${w},${h}`;
  return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
    <polygon points="${areaPts}" fill="${fill}" />
    <polyline points="${pts.join(" ")}" fill="none" stroke="${stroke}" stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round" />
  </svg>`;
}

function buildScoreBarHtml(score, rating) {
  const n = Number(score || 0);
  const pct = Math.min(50, (Math.abs(n) / 10) * 50);
  const cls = n >= 0 ? "pos" : "neg";
  return `
    <div class="score-viz">
      <div class="div-bar" title="Điểm ${n.toFixed(1)} / 10">
        <div class="div-mid"></div>
        <div class="div-fill ${cls}" style="width:${pct.toFixed(1)}%"></div>
      </div>
      <strong class="mono ${cls}">${n >= 0 ? "+" : ""}${n.toFixed(1)}</strong>
      ${rating ? ratingBadge(rating) : ""}
    </div>
  `;
}

function buildRsiBarHtml(rsi) {
  if (rsi === null || rsi === undefined || Number.isNaN(Number(rsi))) {
    return `<span class="mono muted">--</span>`;
  }
  const n = Number(rsi);
  const pct = Math.max(0, Math.min(100, n));
  const cls = n >= 70 ? "overbought" : n <= 30 ? "oversold" : "";
  return `
    <div class="rsi-viz">
      <div class="rsi-track"><div class="rsi-fill ${cls}" style="width:${pct.toFixed(0)}%"></div></div>
      <span class="mono ${n >= 70 ? "neg" : n <= 30 ? "pos" : ""}">${n.toFixed(1)}</span>
    </div>
  `;
}

let toastTimer = null;
function showToast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 3200);
}

function updateConnStatus() {
  const dot = $("conn-dot");
  const label = $("conn-label");
  if ((state.wsConnected || state.wsFuturesConnected) && state.sseConnected) {
    dot.className = "dot live";
    label.textContent = "Trực tuyến (Binance WS + SSE 23/5)";
  } else if (state.sseConnected || state.wsConnected || state.wsFuturesConnected) {
    dot.className = "dot live";
    label.textContent = (state.wsConnected || state.wsFuturesConnected) ? "Binance WS trực tuyến" : "Luồng SSE trực tuyến";
  } else {
    dot.className = "dot err";
    label.textContent = "Đang kết nối lại...";
  }
}

function getFilteredSummaries(list) {
  const raw = state.searchQuery.trim().toUpperCase();
  const q = raw.includes("—") ? raw.split("—")[0].trim() : raw;
  let items = (list || []).filter((item) => {
    if (state.categoryFilter !== "all" && item.category !== state.categoryFilter) return false;
    if (q && !item.symbol.toUpperCase().includes(q) && !String(item.name || "").toUpperCase().includes(q)) return false;
    return true;
  });

  if (state.sortBy === "score_desc") {
    items = items.slice().sort((a, b) => (b.weighted_score ?? b.short_weighted_score ?? 0) - (a.weighted_score ?? a.short_weighted_score ?? 0));
  } else if (state.sortBy === "score_asc") {
    items = items.slice().sort((a, b) => (a.weighted_score ?? a.short_weighted_score ?? 0) - (b.weighted_score ?? b.short_weighted_score ?? 0));
  } else if (state.sortBy === "chg_desc") {
    items = items.slice().sort((a, b) => (b.change_1d_pct ?? b.chg_1h_pct ?? -999) - (a.change_1d_pct ?? a.chg_1h_pct ?? -999));
  } else if (state.sortBy === "chg_asc") {
    items = items.slice().sort((a, b) => (a.change_1d_pct ?? a.chg_1h_pct ?? 999) - (b.change_1d_pct ?? b.chg_1h_pct ?? 999));
  } else if (state.sortBy === "vol_desc") {
    items = items.slice().sort((a, b) => (b.vol_ratio_1d ?? -1) - (a.vol_ratio_1d ?? -1));
  }
  return items;
}

function renderTopHeader() {
  const snap = state.snapshot;
  if (!snap) return;

  $("chart-time").textContent = (snap.updated_at_local || "Đang tải...").split(" ").pop();
  $("price-time").textContent = (snap.price_updated_at_local || snap.updated_at_local || "--").split(" ").pop();

  const fg = snap.sentiment;
  $("fg-val").textContent = fg && fg.fear_greed_value !== null ? `${fg.fear_greed_value} (${fg.fear_greed_label})` : "--";
  $("btcd-val").textContent = fg && fg.btc_dominance_pct ? `${Number(fg.btc_dominance_pct).toFixed(2)}%` : "--";
  const avgEl = $("avg-score-val");
  avgEl.textContent = `${snap.avg_score >= 0 ? "+" : ""}${Number(snap.avg_score).toFixed(1)}`;
  avgEl.className = `mono ${clsSign(snap.avg_score)}`;

  // Category counts
  const all = snap.summaries || [];
  $("cnt-all").textContent = all.length;
  $("cnt-us").textContent = all.filter((s) => s.category === "us_stock").length;
  $("cnt-crypto").textContent = all.filter((s) => s.category === "crypto").length;
  if ($("cnt-commodity")) $("cnt-commodity").textContent = all.filter((s) => s.category === "commodity").length;
  $("cnt-vn").textContent = all.filter((s) => s.category === "vn_stock").length;
  // Sync dynamic symbol select options in modal, datalist, and quick-jump selector
  const symSelect = $("f-symbol");
  if (symSelect && all.length) {
    const currentVal = symSelect.value;
    symSelect.innerHTML = all
      .map((s) => `<option value="${escapeHtml(s.symbol)}">${escapeHtml(s.symbol)} — ${escapeHtml(s.name)}</option>`)
      .join("");
    if (currentVal && all.some((s) => s.symbol === currentVal)) {
      symSelect.value = currentVal;
    }
  }
  const datalist = $("ticker-datalist");
  if (datalist && all.length) {
    datalist.innerHTML = all
      .map((s) => `<option value="${escapeHtml(s.symbol)} — ${escapeHtml(s.name)}"></option>`)
      .join("");
  }
  const quickSel = $("quick-jump-select");
  if (quickSel && all.length) {
    quickSel.innerHTML = `<option value="">Chọn mã nhanh (${all.length})...</option>` +
      all
        .map((s) => `<option value="${escapeHtml(s.symbol)}">${escapeHtml(s.symbol)} (${s.weighted_score >= 0 ? "+" : ""}${fmtNum(s.weighted_score, 1)})</option>`)
        .join("");
    if (state.selectedSymbol && all.some((s) => s.symbol === state.selectedSymbol)) {
      quickSel.value = state.selectedSymbol;
    }
  }

  // Telegram status
  const tg = snap.telegram || {};
  const tgBadge = $("tg-badge");
  if (tg.configured) {
    tgBadge.className = "badge badge-bull";
    tgBadge.textContent = tg.bot_username ? `@${tg.bot_username}` : "Đã kết nối";
    $("tg-desc").innerHTML = "Bot đang bật cảnh báo tự động (SL/TP/Soft SL/Spot DCA) và nhận lệnh <code>/tomtat</code>, <code>/chienluoc</code>, <code>/gia ANT</code>, <code>/lenh</code>.";
  } else if (tg.has_token) {
    tgBadge.className = "badge badge-accent";
    tgBadge.textContent = tg.bot_username ? `@${tg.bot_username} (Chờ /id)` : "Chờ ghép Chat ID";
    $("tg-desc").innerHTML = `Bot <b>@${escapeHtml(tg.bot_username || "telegram_bot")}</b> đã online! Mở Telegram nhắn <code>/id</code> cho Bot để tự động ghép nối Chat ID.`;
  } else {
    tgBadge.className = "badge badge-amber";
    tgBadge.textContent = "Chưa cấu hình";
  }

  const logEl = $("tg-alerts-log");
  if (tg.recent_alerts && tg.recent_alerts.length) {
    logEl.innerHTML = tg.recent_alerts
      .map((a) => `<div><span class="mono">${escapeHtml(a.time.split(" ").pop())}</span> — ${escapeHtml(a.level)} (${escapeHtml(a.order_key)})</div>`)
      .join("");
  } else {
    logEl.innerHTML = "";
  }
}

function _renderRankList(containerId, items, mode) {
  const box = $(containerId);
  if (!box) return;
  if (!items || items.length === 0) {
    box.innerHTML = `<div class="empty-box">Chưa có mã nào trong nhóm này.</div>`;
    return;
  }
  box.innerHTML = items
    .slice(0, 6)
    .map((s, idx) => {
      const sym = s.symbol;
      const price = state.livePrices[sym] ?? s.current_price;
      const selected = state.selectedSymbol === sym ? "selected" : "";
      const prefix = s.currency === "USD" ? "$" : "";
      let metricHtml = "";
      if (mode === "score") {
        const sc = Number(s.weighted_score || 0);
        const cls = sc >= 0 ? "pos" : "neg";
        metricHtml = `<span class="rank-metric mono ${cls}">${sc >= 0 ? "+" : ""}${sc.toFixed(1)}</span>`;
      } else {
        const chg = Number(s.change_1d_pct ?? 0);
        metricHtml = `<span class="rank-metric mono ${clsSign(chg)}">${fmtPct(chg)}</span>`;
      }
      return `
        <button type="button" class="rank-row ${selected}" data-rank-symbol="${escapeHtml(sym)}" title="${escapeHtml(s.name)}">
          <span class="rank-num mono">${idx + 1}</span>
          <span class="rank-asset">
            ${assetAvatarHtml(sym, s.category)}
            <span class="rank-sym">${escapeHtml(sym)}</span>
          </span>
          <span class="rank-price mono" data-price-cell="${escapeHtml(sym)}" data-prefix="${prefix}">${prefix}${fmtPrice(price, sym)}</span>
          ${metricHtml}
        </button>
      `;
    })
    .join("");

  box.querySelectorAll("[data-rank-symbol]").forEach((el) => {
    el.addEventListener("click", () => {
      selectAsset(el.dataset.rankSymbol);
      const drawer = $("detail-drawer");
      if (drawer && window.innerWidth < 1200) {
        drawer.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    });
  });
}

function renderRankingsAndBreadth() {
  const snap = state.snapshot;
  const all = (snap && snap.summaries) || [];
  const byCat = (cat) => (cat === "all" ? all : all.filter((s) => s.category === cat));

  const hotItems = byCat(state.rankFilters.hot)
    .slice()
    .sort((a, b) => Math.abs(Number(b.weighted_score || 0)) - Math.abs(Number(a.weighted_score || 0)));
  const gainItems = byCat(state.rankFilters.gain)
    .slice()
    .sort((a, b) => Number(b.change_1d_pct ?? -999) - Number(a.change_1d_pct ?? -999));
  const loseItems = byCat(state.rankFilters.lose)
    .slice()
    .sort((a, b) => Number(a.change_1d_pct ?? 999) - Number(b.change_1d_pct ?? 999));

  _renderRankList("rank-hot-list", hotItems, "score");
  _renderRankList("rank-gain-list", gainItems, "chg");
  _renderRankList("rank-lose-list", loseItems, "chg");

  // Breadth distribution bar (follows global category/search filter)
  const scoped = getFilteredSummaries(all);
  const total = scoped.length || 1;
  let up = 0;
  let down = 0;
  let flat = 0;
  let bullSig = 0;
  let bearSig = 0;
  for (const s of scoped) {
    const c = Number(s.change_1d_pct ?? 0);
    if (c > 0.05) up++;
    else if (c < -0.05) down++;
    else flat++;
    const sc = Number(s.weighted_score ?? 0);
    if (sc >= 3.0) bullSig++;
    else if (sc <= -3.0) bearSig++;
  }
  const upPct = (up / total) * 100;
  const flatPct = (flat / total) * 100;
  const downPct = (down / total) * 100;
  if ($("breadth-up")) $("breadth-up").style.width = `${upPct.toFixed(1)}%`;
  if ($("breadth-flat")) $("breadth-flat").style.width = `${flatPct.toFixed(1)}%`;
  if ($("breadth-down")) $("breadth-down").style.width = `${downPct.toFixed(1)}%`;
  if ($("breadth-stats")) {
    $("breadth-stats").innerHTML = `
      <span class="pos">Tăng: <strong>${up}</strong> (${upPct.toFixed(0)}%)</span>
      <span class="muted">Đi ngang: <strong>${flat}</strong></span>
      <span class="neg">Giảm: <strong>${down}</strong> (${downPct.toFixed(0)}%)</span>
      <span class="sep">|</span>
      <span>Hội tụ Long ≥+3: <strong class="pos">${bullSig}</strong></span>
      <span>Short ≤-3: <strong class="neg">${bearSig}</strong></span>
    `;
  }
}

function renderHeatmap() {
  renderRankingsAndBreadth();
}

function renderOverviewTable() {
  const snap = state.snapshot;
  const tbody = $("overview-tbody");
  if (!snap || !snap.summaries || snap.summaries.length === 0) {
    tbody.innerHTML = `<tr><td colspan="9" class="empty-cell">Đang thu thập dữ liệu đa khung...</td></tr>`;
    return;
  }

  const filtered = getFilteredSummaries(snap.summaries);
  if (filtered.length === 0) {
    tbody.innerHTML = `<tr><td colspan="9" class="empty-cell">Không có mã nào khớp bộ lọc.</td></tr>`;
    return;
  }

  const sparks = snap.sparklines || {};
  tbody.innerHTML = filtered
    .map((s) => {
      const sym = s.symbol;
      const price = state.livePrices[sym] ?? s.current_price;
      const mState = (snap.market_states || {})[sym] || "";
      const selected = state.selectedSymbol === sym ? "selected" : "";
      const slCap = `${s.suggested_sl_pct ?? "--"}% / ${s.suggested_position_usd ? "$" + fmtNum(s.suggested_position_usd, 0) : "--"}`;

      return `
        <tr class="clickable-row ${selected}" data-symbol="${escapeHtml(sym)}">
          <td>
            <div class="sym-row-wrap">
              ${assetAvatarHtml(sym, s.category)}
              <div class="sym-cell">
                <div class="sym-top">
                  <strong>${escapeHtml(sym)}</strong>
                  ${stateBadge(mState)}
                </div>
                <small>${escapeHtml(s.name)}</small>
              </div>
            </div>
          </td>
          <td class="num mono"><strong data-price-cell="${escapeHtml(sym)}">${fmtPrice(price, sym)}</strong></td>
          <td class="spark-cell">${buildSparklineSvg(sparks[sym], 72, 22)}</td>
          <td class="num mono">
            <div class="stack-cell">
              <span class="${clsSign(s.change_1d_pct)}">${fmtPct(s.change_1d_pct)}</span>
              <small class="${clsSign(s.change_1h_pct)}">1H ${fmtPct(s.change_1h_pct)}</small>
            </div>
          </td>
          <td class="num mono">
            <div class="stack-cell" title="KL 1D: ${s.volume_1d ? fmtCompactVol(s.volume_1d, false) : '--'} | VolR 4H: ${s.vol_ratio_4h ? Number(s.vol_ratio_4h).toFixed(2) + 'x' : '--'}">
              <span>${s.currency === "USD" && s.dollar_vol_1d ? fmtCompactVol(s.dollar_vol_1d, true) : fmtCompactVol(s.volume_1d, false)}</span>
              <small class="${s.vol_ratio_1d >= 1.5 ? "warn" : s.vol_ratio_1d >= 1.2 ? "pos" : ""}">${s.vol_ratio_1d !== null && s.vol_ratio_1d !== undefined ? Number(s.vol_ratio_1d).toFixed(2) + "x" : "--"}${s.vol_ratio_4h !== null && s.vol_ratio_4h !== undefined ? " · 4H " + Number(s.vol_ratio_4h).toFixed(1) + "x" : ""}</small>
            </div>
          </td>
          <td>${buildScoreBarHtml(s.weighted_score, s.rating_5_tier)}</td>
          <td>${buildRsiBarHtml(s.rsi_4h)}</td>
          <td class="num mono">
            <div class="stack-cell">
              <span class="pos">${fmtPrice(s.support_near, sym)}</span>
              <small class="neg">${fmtPrice(s.resistance_near, sym)}</small>
            </div>
          </td>
          <td class="num mono">
            <div class="stack-cell">
              <span>${slCap}</span>
              <small>TP1 ${fmtPrice(s.tp1_price, sym)}</small>
            </div>
          </td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll("tr[data-symbol]").forEach((tr) => {
    tr.addEventListener("click", () => selectAsset(tr.dataset.symbol));
  });

  if (!state.selectedSymbol && filtered.length > 0) {
    selectAsset(filtered[0].symbol);
  }
}

function renderShortTable() {
  const snap = state.snapshot;
  const tbody = $("short-tbody");
  if (!snap || !snap.short_summaries) return;

  const filtered = getFilteredSummaries(snap.short_summaries);
  tbody.innerHTML = filtered
    .map((s) => {
      const sym = s.symbol;
      const price = state.livePrices[sym] ?? s.current_price;
      return `
        <tr class="clickable-row" data-short-symbol="${escapeHtml(sym)}">
          <td><strong>${escapeHtml(sym)}</strong></td>
          <td class="num mono" data-price-cell="${escapeHtml(sym)}">${fmtPrice(price, sym)}</td>
          <td class="num mono muted">${fmtPct(s.chg_15m_pct)} / ${fmtPct(s.chg_30m_pct)} / ${fmtPct(s.chg_1h_pct)}</td>
          <td>${buildScoreBarHtml(s.short_weighted_score, s.short_rating)}</td>
          <td class="num mono ${clsSign(s.context_4h_score)}">${fmtNum(s.context_4h_score, 1)}</td>
          <td>${buildRsiBarHtml(s.rsi_15m)}</td>
          <td class="num mono muted">${fmtPrice(s.s1_1h, sym)} / ${fmtPrice(s.r1_1h, sym)}</td>
          <td class="num mono">${s.short_sl_pct ?? "--"}% / ${s.short_pos_usd ? "$" + fmtNum(s.short_pos_usd, 0) : "--"}</td>
          <td class="trigger-cell">${escapeHtml(s.short_signal)}</td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll("tr[data-short-symbol]").forEach((tr) => {
    tr.addEventListener("click", () => {
      document.querySelector('.tab-btn[data-tab="overview"]').click();
      selectAsset(tr.dataset.shortSymbol);
    });
  });
}

function renderMacroAndDeriv() {
  const snap = state.snapshot;
  if (!snap) return;

  $("deriv-tbody").innerHTML = (snap.derivatives || [])
    .map((d) => {
      const oiM = d.open_interest_usd ? d.open_interest_usd / 1e6 : null;
      return `
        <tr>
          <td><strong>${escapeHtml(d.symbol)}</strong></td>
          <td class="num mono">${fmtNum(d.mark_price, 2)}</td>
          <td class="num mono ${clsSign(d.basis_pct)}">${fmtNum(d.basis_pct, 3)}%</td>
          <td class="num mono ${clsSign(d.funding_rate_pct)}">${fmtNum(d.funding_rate_pct, 4)}%</td>
          <td class="num mono">${fmtNum(d.annualized_funding_pct, 2)}%</td>
          <td class="num mono">${oiM ? "$" + fmtNum(oiM, 1) + "M" : "--"}</td>
          <td class="num mono">${fmtNum(d.long_short_ratio, 2)}</td>
          <td class="num mono">${fmtNum(d.taker_buy_sell_ratio, 2)}</td>
          <td class="muted">${escapeHtml(d.sentiment_note)}</td>
        </tr>
      `;
    })
    .join("");

  $("macro-tbody").innerHTML = (snap.macros || [])
    .map(
      (m) => `
      <tr>
        <td><strong>${escapeHtml(m.symbol)}</strong></td>
        <td class="muted">${escapeHtml(m.name)}</td>
        <td class="mono">${escapeHtml(m.timeframe)}</td>
        <td class="num mono">${fmtNum(m.close, 2)}</td>
        <td class="num mono ${clsSign(m.change_pct)}">${fmtPct(m.change_pct)}</td>
        <td class="num mono">${fmtNum(m.rsi14, 1)}</td>
        <td class="muted">${escapeHtml(m.structure)}</td>
        <td class="num mono ${clsSign(m.tf_score)}">${fmtNum(m.tf_score, 1)}</td>
        <td class="mono muted">${escapeHtml(m.candle_time_local)}</td>
      </tr>
    `
    )
    .join("");
}

function evaluateOrderClientSide(order) {
  const live = state.livePrices[order.symbol] ?? order.live_price;
  if (!live || !order.entry) return order;
  const isShort = String(order.direction || "").toLowerCase().includes("short");
  const distEntry = ((live - order.entry) / order.entry) * 100;
  const slDist = Math.abs(order.sl - order.entry);
  const tp1Hit = Boolean(order.tp1_hit);
  const partialPnl = Number(order.realized_partial_pnl || 0);
  let unrealPnl = order.unrealized_pnl_usd;
  let unrealR = order.unrealized_r;
  let distSl = order.dist_to_sl_pct;
  let distTp1 = order.dist_to_tp1_pct;
  let distTp2 = order.dist_to_tp2_pct;
  let alert = order.alert;

  if (order.status === "Đang mở") {
    const move = isShort ? order.entry - live : live - order.entry;
    if (order.capital_usd) unrealPnl = partialPnl + order.capital_usd * (move / order.entry);
    let refDist = slDist;
    if (refDist <= 1e-9 && order.tp1) {
      const stCode = String(order.strategy || "").toUpperCase();
      const mult = ["SFP", "PULLBACK", "VCP", "MEAN_REV", "ORDERFLOW"].includes(stCode) ? 1.0 : 1.5;
      refDist = Math.abs(order.tp1 - order.entry) / mult;
    }
    if (refDist > 0) unrealR = move / refDist;
    distSl = isShort ? ((order.sl - live) / live) * 100 : ((live - order.sl) / live) * 100;
    if (order.tp1) distTp1 = isShort ? ((live - order.tp1) / live) * 100 : ((order.tp1 - live) / live) * 100;
    if (order.tp2) distTp2 = isShort ? ((live - order.tp2) / live) * 100 : ((order.tp2 - live) / live) * 100;

    if (tp1Hit) {
      if (distSl <= 0) alert = "CẢNH BÁO: Giá chạm mức Hòa vốn (BE)!";
      else if (distTp2 !== null && distTp2 !== undefined && distTp2 <= 0) alert = "TÍN HIỆU: Đã chạm vùng TP2!";
      else alert = `✓ Đã chốt 50% TP1 (+$${fmtNum(partialPnl, 2)}) · SL Hòa vốn`;
    } else if (distSl <= 0) alert = "CẢNH BÁO: Giá đã chạm/vượt SL!";
    else if (distSl <= 1.5) alert = `Cảnh báo: Chỉ cách SL ${distSl.toFixed(2)}%`;
    else if (distTp2 !== null && distTp2 !== undefined && distTp2 <= 0) alert = "TÍN HIỆU: Đã chạm vùng TP2!";
    else if (distTp1 !== null && distTp1 !== undefined && distTp1 <= 0) alert = "TÍN HIỆU: Đã chạm vùng TP1 (Chốt 50% + BE)";
    else alert = "Theo dõi bình thường";
  } else if (order.status === "Chờ khớp") {
    const hit = (isShort && live >= order.entry) || (!isShort && live <= order.entry);
    alert = hit ? "CHÚ Ý: Giá đã chạm/vượt vùng Entry chờ khớp!" : `Cách Entry ${Math.abs(distEntry).toFixed(2)}%`;
  }

  return {
    ...order,
    live_price: live,
    unrealized_pnl_usd: unrealPnl,
    unrealized_r: unrealR,
    dist_to_entry_pct: distEntry,
    dist_to_sl_pct: distSl,
    dist_to_tp1_pct: distTp1,
    dist_to_tp2_pct: distTp2,
    alert,
  };
}

function strategyBadgeHtml(code) {
  const map = {
    SFP: ["SFP · Thanh khoản", "strat-sfp"],
    PULLBACK: ["Pullback hợp lưu", "strat-pullback"],
    VCP: ["VCP · Nén nổ", "strat-vcp"],
    MEAN_REV: ["MeanRev · Phân kỳ", "strat-mean_rev"],
    ORDERFLOW: ["Orderflow · Phái sinh", "strat-orderflow"],
    TREND_EMA_1D: ["Trend EMA20/50 1D", "strat-trend_ema_1d"],
    DONCHIAN_1D: ["Donchian 20D/10D", "strat-donchian_1d"],
    RESERVE: ["Dự phòng / Spot DCA", "strat-manual"],
    MULTI_TF_4H: ["Lệnh cũ (Chưa gắn PP)", "strat-manual"],
    SHORT_15M_1H: ["Lệnh cũ (Chưa gắn PP)", "strat-manual"],
    MANUAL: ["Thủ công", "strat-manual"],
  };
  const key = String(code || "MANUAL").toUpperCase();
  const [label, cls] = map[key] || [key, "strat-manual"];
  return `<span class="strat-badge ${cls}">${escapeHtml(label)}</span>`;
}

function normalizeTimeframeGroupClient(tf) {
  const raw = String(tf || "").trim().toUpperCase();
  if (!raw) return "4H";
  if (raw.includes("15M") || raw.includes("30M") || raw.includes("15P") || raw.includes("30P") || raw.includes("1H") || raw === "SHORT" || raw.includes("NGẮN") || raw.includes("NGAN")) {
    return "SHORT";
  }
  if (raw.includes("4H")) return "4H";
  if (raw.includes("1D") || raw === "D" || raw.includes("NGÀY") || raw.includes("DAY")) return "1D";
  if (raw.includes("1W") || raw === "W" || raw.includes("TUẦN") || raw.includes("WEEK")) return "1W";
  if (raw === "1M" || raw.includes("THÁNG") || raw.includes("MONTH")) return "1M";
  return "4H";
}

function formatTimeframeNoteClient(tf) {
  const raw = String(tf || "").trim();
  const up = raw.toUpperCase();
  if (up === "15M") return "Khung ngắn · 15M";
  if (up === "30M") return "Khung ngắn · 30M";
  if (up === "1H") return "Khung ngắn · 1H";
  if (up.includes("15P") || up.includes("30P") || up === "SHORT") return "Khung ngắn · 15p-1H";
  if (up === "4H") return "Khung 4H";
  if (up === "1D") return "Khung Ngày (1D)";
  if (up === "1W") return "Khung Tuần (1W)";
  if (up === "1M") return "Khung Tháng (1M)";
  return raw || "Khung 4H";
}

function renderOrdersAndHeat() {
  const snap = state.snapshot;
  if (!snap) return;

  const active = (snap.active_orders || []).map(evaluateOrderClientSide);
  let openRisk = 0;
  let openNotional = 0;
  let pendingNotional = 0;
  let totalPnl = 0;
  let unbankedPnl = 0;
  let openCnt = 0;
  let pendingCnt = 0;

  for (const o of active) {
    const cap = Number(o.capital_usd || 0);
    if (o.status === "Đang mở") {
      openCnt++;
      openNotional += cap;
      if (o.capital_usd && o.entry > 0) {
        openRisk += (o.capital_usd * Math.abs(o.entry - o.sl)) / o.entry;
      }
      if (o.unrealized_pnl_usd !== null && o.unrealized_pnl_usd !== undefined) {
        const val = Number(o.unrealized_pnl_usd);
        const banked = o.tp1_hit ? Number(o.realized_partial_pnl || 0) : 0;
        totalPnl += val;
        unbankedPnl += val - banked;
      }
    } else if (o.status === "Chờ khớp") {
      pendingCnt++;
      pendingNotional += cap;
    }
  }

  const maxRisk = Number((snap.portfolio_heat && snap.portfolio_heat.max_risk_usd) || 1200);
  const heatPct = (openRisk / maxRisk) * 100;
  const pSummary = snap.performance || {};
  const netRealized = Number(pSummary.net_pnl_usd || 0);
  const totalCombined = netRealized + unbankedPnl;
  const bankedOpen = totalPnl - unbankedPnl;

  $("heat-risk").textContent = `$${fmtNum(openRisk, 2)}`;
  if ($("heat-risk-sub")) $("heat-risk-sub").textContent = `Hạn mức $${fmtNum(maxRisk, 0)}`;
  if ($("heat-notional")) {
    $("heat-notional").textContent = `$${fmtNum(openNotional, 0)}`;
  }
  if ($("heat-notional-sub")) {
    $("heat-notional-sub").textContent = `Chờ $${fmtNum(pendingNotional, 0)} · Tổng $${fmtNum(openNotional + pendingNotional, 0)}`;
  }

  const pnlEl = $("heat-pnl");
  pnlEl.textContent = fmtSignedUsd(unbankedPnl);
  pnlEl.className = `mono big-num ${clsSign(unbankedPnl)}`;
  if ($("heat-pnl-sub")) {
    $("heat-pnl-sub").textContent = bankedOpen > 0 ? `Gồm TP1: ${fmtSignedUsd(totalPnl)}` : "Chưa chốt";
  }

  if ($("heat-total-pnl")) {
    const tEl = $("heat-total-pnl");
    tEl.textContent = fmtSignedUsd(totalCombined);
    tEl.className = `mono big-num ${clsSign(totalCombined)}`;
  }
  if ($("heat-total-pnl-sub")) {
    $("heat-total-pnl-sub").textContent = `Đã chốt: ${fmtSignedUsd(netRealized)}`;
  }

  const fill = $("heat-fill");
  fill.style.width = `${Math.min(100, heatPct)}%`;
  fill.className = `heat-fill ${heatPct > 100 ? "danger" : heatPct >= 70 ? "warn" : ""}`;

  const badge = $("heat-badge");
  if (openRisk > maxRisk) {
    badge.className = "badge badge-bear";
    badge.textContent = "Vượt hạn mức";
  } else if (heatPct >= 70) {
    badge.className = "badge badge-amber";
    badge.textContent = "Cẩn trọng";
  } else {
    badge.className = "badge badge-bull";
    badge.textContent = "Hợp lệ";
  }
  $("heat-pct-label").textContent = `${heatPct.toFixed(1)}% hạn mức $${fmtNum(maxRisk, 0)}`;
  $("heat-counts").textContent = `Mở: ${openCnt} | Chờ: ${pendingCnt}`;

  const listEl = $("active-orders-list");
  if (active.length === 0) {
    listEl.innerHTML = `<div class="empty-box">Chưa có lệnh đang mở hoặc chờ khớp. Bấm "Thêm lệnh" hoặc chọn mã rồi bấm "Đặt lệnh mã này".</div>`;
  } else {
    listEl.innerHTML = active
      .map((o) => {
        const alertCls =
          o.alert.includes("chạm/vượt SL")
            ? "alert-danger"
            : o.alert.includes("cách SL") || o.alert.includes("Entry chờ khớp")
            ? "alert-warn"
            : o.alert.includes("TP")
            ? "alert-good"
            : "";
        const pnlCls = clsSign(o.unrealized_pnl_usd);
        const pnlStr =
          o.unrealized_pnl_usd !== null && o.unrealized_pnl_usd !== undefined
            ? `${o.unrealized_pnl_usd >= 0 ? "+" : "-"}$${fmtNum(Math.abs(o.unrealized_pnl_usd), 2)} (${o.unrealized_r >= 0 ? "+" : ""}${fmtNum(o.unrealized_r, 2)}R)`
            : "--";
        return `
          <div class="order-item ${alertCls}">
            <div class="order-top">
              <strong>${escapeHtml(o.symbol)} <span class="muted">(${escapeHtml(formatTimeframeNoteClient(o.timeframe))})</span></strong>
              <div>
                <span class="badge ${o.status === "Đang mở" ? "badge-accent" : "badge-amber"}">${escapeHtml(o.status)}</span>
                ${o.tp1_hit ? `<span class="badge badge-bull" style="margin-left:4px" title="Đã chốt 50% TP1 và dời SL về Hòa vốn">✓ TP1 50% · BE</span>` : ""}
              </div>
            </div>
            <div class="order-meta">${strategyBadgeHtml(o.strategy)} <span style="margin-left:4px">${escapeHtml(o.direction)}</span></div>
            <div class="order-grid mono">
              <span>Live: <strong>${fmtPrice(o.live_price, o.symbol)}</strong></span>
              <span>Entry: ${fmtPrice(o.entry, o.symbol)}</span>
              <span>SL: ${fmtPrice(o.sl, o.symbol)} (${o.dist_to_sl_pct !== null && o.dist_to_sl_pct !== undefined ? o.dist_to_sl_pct.toFixed(2) + "%" : "--"})</span>
              <span>Vốn: ${o.capital_usd ? "$" + fmtNum(o.capital_usd, 0) : "--"}</span>
            </div>
            ${o.status === "Đang mở" ? `<div class="order-pnl-row mono ${pnlCls}"><span>PnL tạm tính</span><strong>${pnlStr}</strong></div>` : ""}
            <div class="order-alert-bar">${escapeHtml(o.alert)}</div>
            <div class="order-btns">
              <button type="button" class="btn btn-secondary btn-sm" data-close-order="${o.row_num}">Đóng / Sửa</button>
              <button type="button" class="btn btn-danger btn-sm" data-del-order="${o.row_num}">Xóa</button>
            </div>
          </div>
        `;
      })
      .join("");

    listEl.querySelectorAll("[data-close-order]").forEach((btn) => {
      btn.addEventListener("click", () => openEditOrderModal(Number(btn.dataset.closeOrder)));
    });
    listEl.querySelectorAll("[data-del-order]").forEach((btn) => {
      btn.addEventListener("click", () => deleteOrder(Number(btn.dataset.delOrder)));
    });
  }

  // Render Bot Strategy Brain insight (Primary Call, $100/$50 Risk, Circuit Breaker, Soft SL, BTC DCA)
  const brainEl = $("bot-brain-box");
  if (brainEl && snap.bot_insight) {
    const bi = snap.bot_insight;
    const gov = bi.governance || {};
    const pc = bi.primary_call;
    const dca = bi.btc_dca || {};
    const softSl = bi.soft_sl_warnings || [];
    const guards = bi.active_guards || [];

    const riskCls = gov.downscaled_to_50 ? "badge-amber" : "badge-bull";
    const cbCls = gov.circuit_breaker_active ? "badge-bear" : "badge-bull";
    const pcHtml = pc
      ? `<div class="brain-row"><strong>Kèo chủ đạo:</strong> <span class="${pc.direction === "LONG" ? "pos" : "neg"}">${escapeHtml(pc.direction)} ${escapeHtml(pc.symbol)}</span> (${pc.weighted_score >= 0 ? "+" : ""}${fmtNum(pc.weighted_score, 1)})<div class="muted">${escapeHtml(pc.entry_text)} | SL ${pc.sl} | TP1 ${pc.tp1}</div></div>`
      : `<div class="brain-row muted">Kèo chủ đạo: Bộ lọc đang chặn kèo đuổi / chờ xác nhận nến đóng.</div>`;
    const softHtml = softSl.length
      ? `<div class="brain-warn">⚠️ Soft SL: ${softSl.map((w) => `${escapeHtml(w.symbol)} #${w.order_id} (${escapeHtml(w.reason)})`).join(" ; ")}</div>`
      : "";
    const dcaHtml = dca.message
      ? `<div class="brain-row muted">${dca.active ? "💎 " : ""}${escapeHtml(dca.message)}</div>`
      : "";
    const usDca = bi.us_equity_dca || {};
    const usZones = usDca.active_zones || [];
    const usWatch = usDca.watchlist || [];
    const usDcaHtml = usZones.length
      ? `<div class="brain-row"><strong>🇺🇸 DCA Cổ phiếu Mỹ (-15%..-30% từ đỉnh):</strong><div>${usZones.slice(0, 5).map((z) => `<span class="badge ${z.confirmed_reversal ? "badge-bull" : "badge-accent"}">${escapeHtml(z.symbol)} -${fmtNum(z.discount_pct, 1)}% ($${fmtNum(z.price, 2)} · ${escapeHtml(z.tier)})</span>`).join(" ")}</div></div>`
      : (usWatch.length
          ? `<div class="brain-row muted">🇺🇸 DCA Mỹ (-15%..-30%): Chờ ${usWatch.slice(0, 4).map((w) => `${escapeHtml(w.symbol)} (-${fmtNum(w.discount_pct, 1)}%)`).join(", ")}</div>`
          : (usDca.summary_note ? `<div class="brain-row muted">🇺🇸 ${escapeHtml(usDca.summary_note)}</div>` : ""));
    const guardHtml = guards.length
      ? `<div class="brain-row muted">🛡️ Chặn nhiễu: ${guards.map((g) => `<b>${escapeHtml(g.symbol)}</b>`).join(", ")}</div>`
      : "";
    const five = bi.five_strategy_signals || [];
    const fiveHtml = five.length
      ? `<div class="brain-row"><strong>Tín hiệu 7 phương thức tối ưu (${five.length}):</strong><div>${five.slice(0, 5).map((s) => `${strategyBadgeHtml(s.strategy)} <span class="mono">${escapeHtml(s.symbol)} ${escapeHtml(s.direction)} <span class="muted">[${escapeHtml(s.timeframe_note || formatTimeframeNoteClient(s.timeframe))} · Risk $${fmtNum(s.risk_usd || 100, 0)}]</span></span>`).join(" ")}</div></div>`
      : `<div class="brain-row muted">7 phương thức ($10k): Đang quét 1D/4H/1H tìm setup đạt chuẩn...</div>`;
    const scaleWatch = bi.candle_scale_in_watch || [];
    const scaleHtml = scaleWatch.length
      ? `<div class="brain-row"><strong>Nạp 60% Core → 40% Cụm nến (${scaleWatch.length}):</strong><div>${scaleWatch.slice(0, 4).map((w) => {
          const stText = w.triggered ? `🔥 ${escapeHtml(w.trigger_label)}` : "⏳ Chờ 1D Marubozu >1.3x / 4H SFP·ShootingStar";
          return `<span class="badge ${w.triggered ? "badge-bull" : "badge-amber"}">${escapeHtml(w.symbol)} ${escapeHtml(w.direction)}: ${stText}</span>`;
        }).join(" ")}</div></div>`
      : "";

    const cbLim = gov.circuit_breaker_limit || 5;
    const cbCur = gov.consecutive_losses_today || 0;
    brainEl.innerHTML = `
      <div class="brain-badges">
        <span class="badge ${riskCls}">Risk 4H: $${fmtNum(gov.effective_4h_risk_usd || 100, 0)}</span>
        <span class="badge ${cbCls}">${gov.circuit_breaker_active ? "Ngắt mạch 24h (" + cbCur + "/" + cbLim + " SL)" : "Circuit: An toàn (" + cbCur + "/" + cbLim + " SL)"}</span>
      </div>
      ${pcHtml}${scaleHtml}${fiveHtml}${softHtml}${dcaHtml}${usDcaHtml}${guardHtml}
    `;
  }

  renderJournalTab(active);
}

function fmtSignedUsd(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  const n = Number(val);
  return `${n >= 0 ? "+" : "-"}$${fmtNum(Math.abs(n), 2)}`;
}

function renderJournalTab(evaluatedActive) {
  const snap = state.snapshot;
  if (!snap) return;
  const activeList = Array.isArray(evaluatedActive)
    ? evaluatedActive
    : (snap.active_orders || []).map(evaluateOrderClientSide);
  const activeById = {};
  const liveUnbankedByStrat = {};
  const liveTotalByStrat = {};
  const liveUnbankedByTf = {};
  const liveTotalByTf = {};
  let totalOpenPnl = 0;
  let unbankedFloatingPnl = 0;
  for (const a of activeList) {
    activeById[Number(a.row_num)] = a;
    if (a.status === "Đang mở" && a.unrealized_pnl_usd !== null && a.unrealized_pnl_usd !== undefined) {
      const val = Number(a.unrealized_pnl_usd);
      const banked = a.tp1_hit ? Number(a.realized_partial_pnl || 0) : 0;
      const runnerVal = val - banked;
      totalOpenPnl += val;
      unbankedFloatingPnl += runnerVal;
      const stKey = String(a.strategy || "MANUAL").toUpperCase();
      liveTotalByStrat[stKey] = (liveTotalByStrat[stKey] || 0) + val;
      liveUnbankedByStrat[stKey] = (liveUnbankedByStrat[stKey] || 0) + runnerVal;
      const tfKey = String(a.timeframe_group || normalizeTimeframeGroupClient(a.timeframe)).toUpperCase();
      liveTotalByTf[tfKey] = (liveTotalByTf[tfKey] || 0) + val;
      liveUnbankedByTf[tfKey] = (liveUnbankedByTf[tfKey] || 0) + runnerVal;
    }
  }

  const p = snap.performance || {};
  const netRealized = Number(p.net_pnl_usd || 0);
  const totalCombined = netRealized + unbankedFloatingPnl;
  const bankedInOpen = totalOpenPnl - unbankedFloatingPnl;
  const openSubHtml = bankedInOpen > 0
    ? `<small class="perf-sub muted">Cả TP1 đang giữ: <span class="${clsSign(totalOpenPnl)}">${fmtSignedUsd(totalOpenPnl)}</span></small>`
    : `<small class="perf-sub muted">Chưa tính phần đã chốt</small>`;
  const totalOrd = Number(p.total_orders || 0);
  const openOrd = Number(p.open_orders || 0);
  const pendingOrd = Number(p.pending_orders || 0);
  const fullyClosedOrd = Math.max(0, totalOrd - openOrd - pendingOrd);
  const tp1OpenCnt = Math.max(0, Number(p.closed_orders || 0) - fullyClosedOrd);
  const ordSubTxt = tp1OpenCnt > 0
    ? `Mở: ${openOrd} (${tp1OpenCnt} chốt TP1)${pendingOrd > 0 ? ` · Chờ: ${pendingOrd}` : ""}`
    : `Mở: ${openOrd} · Chờ: ${pendingOrd}`;
  $("perf-summary").innerHTML = `
    <div class="perf-tile"><span>Tổng lệnh / Đóng hẳn</span><strong class="mono">${totalOrd} / ${fullyClosedOrd}</strong><small class="perf-sub muted">${ordSubTxt}</small></div>
    <div class="perf-tile"><span>Win Rate</span><strong class="mono">${fmtNum(p.win_rate_pct, 1)}% (${p.wins || 0}W - ${p.losses || 0}L)</strong></div>
    <div class="perf-tile"><span>PnL đang chạy (Chưa chốt)</span><strong class="mono ${clsSign(unbankedFloatingPnl)}">${fmtSignedUsd(unbankedFloatingPnl)}</strong>${openSubHtml}</div>
    <div class="perf-tile"><span>Lãi / Lỗ ròng (Đã chốt + Mở)</span><strong class="mono ${clsSign(netRealized)}">${fmtSignedUsd(netRealized)}</strong><small class="perf-sub">Tổng ròng: <strong class="mono ${clsSign(totalCombined)}" style="display:inline;font-size:12px">${fmtSignedUsd(totalCombined)}</strong></small></div>
    <div class="perf-tile"><span>PF / Expectancy / MaxDD</span><strong class="mono">${fmtNum(p.profit_factor, 2)}</strong><small class="perf-sub muted">Exp <span class="${clsSign(p.expectancy_usd)}">${fmtSignedUsd(p.expectancy_usd || 0)}</span> · DD <span class="${Number(p.max_drawdown_usd || 0) > 0 ? "neg" : "muted"}">-$${fmtNum(p.max_drawdown_usd || 0, 0)}</span></small></div>
  `;

  // Render 7-Strategy Leaderboard Table sorted by Total Value Earned (Realized + Live PnL)
  const rawStratRows = p.by_strategy || [];
  const enrichedStrats = rawStratRows.map((r) => {
    const stCode = String(r.strategy || "").toUpperCase();
    const liveTotalPnl = liveTotalByStrat[stCode];
    const liveRunnerPnl = liveUnbankedByStrat[stCode];
    const hasLiveStrat = r.open_orders > 0 && liveTotalPnl !== undefined;
    const realizedPnl = Number(r.net_pnl_usd || 0);
    let totalValuePnl = realizedPnl;
    if (hasLiveStrat && r.closed_orders === 0) {
      totalValuePnl = Number(liveTotalPnl || 0);
    } else if (hasLiveStrat && liveRunnerPnl !== undefined) {
      totalValuePnl = realizedPnl + Number(liveRunnerPnl || 0);
    }
    return { r, stCode, liveTotalPnl, liveRunnerPnl, hasLiveStrat, realizedPnl, totalValuePnl };
  });
  enrichedStrats.sort((a, b) => {
    const aHas = a.r.total_orders > 0 ? 1 : 0;
    const bHas = b.r.total_orders > 0 ? 1 : 0;
    if (bHas !== aHas) return bHas - aHas;
    if (Math.abs(b.totalValuePnl - a.totalValuePnl) > 0.005) return b.totalValuePnl - a.totalValuePnl;
    return Number(b.r.net_pnl_usd || 0) - Number(a.r.net_pnl_usd || 0);
  });

  const activeRanked = enrichedStrats.filter((x) => x.r.closed_orders > 0 || x.hasLiveStrat);
  const topItem = activeRanked.length > 0 ? activeRanked[0] : null;
  const bestCode = topItem ? topItem.r.strategy : (p.best_strategy || "");
  const bestBadgeEl = $("best-strategy-badge");
  if (bestBadgeEl) {
    bestBadgeEl.textContent = topItem
      ? `🏆 Top 1: ${topItem.r.label} (${fmtSignedUsd(topItem.totalValuePnl)})`
      : "Chưa có lệnh để xếp hạng";
  }
  const stratBody = $("strategy-stats-tbody");
  if (stratBody) {
    stratBody.innerHTML = enrichedStrats.length
      ? enrichedStrats
          .map((item, idx) => {
            const { r, liveTotalPnl, liveRunnerPnl, hasLiveStrat, realizedPnl } = item;
            const isBest = Boolean(topItem && r.strategy === bestCode);
            const hasActivity = r.closed_orders > 0 || hasLiveStrat;
            const wrCls = r.win_rate_pct >= 60 ? "" : r.win_rate_pct >= 40 ? "mid" : "low";
            const rankHtml = isBest
              ? `<span class="badge badge-bull">🏆 Top 1</span>`
              : hasActivity
              ? `<span class="badge badge-neutral">#${idx + 1}</span>`
              : `<span class="muted">Chờ lệnh đóng</span>`;
            let pnlCellHtml = `<span class="${clsSign(realizedPnl)}"><strong>${fmtSignedUsd(realizedPnl)}</strong></span>`;
            if (hasLiveStrat && r.closed_orders === 0) {
              pnlCellHtml = `<span class="${clsSign(liveTotalPnl)}"><strong>${fmtSignedUsd(liveTotalPnl)}</strong></span><span class="pnl-live-tag">Live</span>`;
            } else if (hasLiveStrat && liveRunnerPnl !== undefined) {
              pnlCellHtml = `<div class="stack-cell"><strong class="${clsSign(realizedPnl)}">${fmtSignedUsd(realizedPnl)}</strong><small class="${clsSign(liveRunnerPnl)}">${fmtSignedUsd(liveRunnerPnl)} <span class="pnl-live-tag">Live</span></small></div>`;
            }
            return `
              <tr class="${isBest ? "selected" : ""}">
                <td>${strategyBadgeHtml(r.strategy)} <span style="margin-left:6px">${escapeHtml(r.label)}</span></td>
                <td class="num mono">${r.total_orders}</td>
                <td class="num mono muted">${r.open_orders} / ${r.pending_orders}</td>
                <td class="num mono">${r.closed_orders} (${r.wins}W-${r.losses}L)</td>
                <td>
                  <div class="wr-viz">
                    <div class="wr-track"><div class="wr-fill ${wrCls}" style="width:${Math.min(100, r.win_rate_pct || 0).toFixed(0)}%"></div></div>
                    <strong class="mono">${fmtNum(r.win_rate_pct, 1)}%</strong>
                  </div>
                </td>
                <td class="num mono">${fmtNum(r.profit_factor, 2)}</td>
                <td class="num mono ${clsSign(r.expectancy_usd)}">${fmtSignedUsd(r.expectancy_usd || 0)}</td>
                <td class="num mono">${pnlCellHtml}</td>
                <td>${rankHtml}</td>
              </tr>
            `;
          })
          .join("")
      : `<tr><td colspan="9" class="empty-cell">Chưa có thống kê phương thức.</td></tr>`;
  }

  // Render Timeframe Breakdown Table (Parameter/Note, NOT a method)
  const tfRows = p.by_timeframe || [];
  const tfBody = $("timeframe-stats-tbody");
  if (tfBody) {
    tfBody.innerHTML = tfRows.length
      ? tfRows
          .map((r) => {
            const wrCls = r.win_rate_pct >= 60 ? "" : r.win_rate_pct >= 40 ? "mid" : "low";
            const tfCode = String(r.timeframe_group || "").toUpperCase();
            const liveTotalTf = liveTotalByTf[tfCode];
            const liveRunnerTf = liveUnbankedByTf[tfCode];
            const hasLiveTf = r.open_orders > 0 && liveTotalTf !== undefined;
            const realizedPnl = Number(r.net_pnl_usd || 0);
            let pnlCellHtml = `<span class="${clsSign(realizedPnl)}"><strong>${fmtSignedUsd(realizedPnl)}</strong></span>`;
            if (hasLiveTf && r.closed_orders === 0) {
              pnlCellHtml = `<span class="${clsSign(liveTotalTf)}"><strong>${fmtSignedUsd(liveTotalTf)}</strong></span><span class="pnl-live-tag">Live</span>`;
            } else if (hasLiveTf && liveRunnerTf !== undefined) {
              pnlCellHtml = `<div class="stack-cell"><strong class="${clsSign(realizedPnl)}">${fmtSignedUsd(realizedPnl)}</strong><small class="${clsSign(liveRunnerTf)}">${fmtSignedUsd(liveRunnerTf)} <span class="pnl-live-tag">Live</span></small></div>`;
            }
            return `
              <tr>
                <td><span class="badge badge-neutral">${escapeHtml(r.label)}</span></td>
                <td class="num mono">${r.total_orders}</td>
                <td class="num mono muted">${r.open_orders} / ${r.pending_orders}</td>
                <td class="num mono">${r.closed_orders} (${r.wins}W-${r.losses}L)</td>
                <td>
                  <div class="wr-viz">
                    <div class="wr-track"><div class="wr-fill ${wrCls}" style="width:${Math.min(100, r.win_rate_pct || 0).toFixed(0)}%"></div></div>
                    <strong class="mono">${fmtNum(r.win_rate_pct, 1)}%</strong>
                  </div>
                </td>
                <td class="num mono">${fmtNum(r.profit_factor, 2)}</td>
                <td class="num mono ${clsSign(r.expectancy_usd)}">${fmtSignedUsd(r.expectancy_usd || 0)}</td>
                <td class="num mono">${pnlCellHtml}</td>
              </tr>
            `;
          })
          .join("")
      : `<tr><td colspan="8" class="empty-cell">Chưa có thống kê theo khung thời gian.</td></tr>`;
  }

  // Render $10,000 @ 2x-3x Leverage Portfolio Allocation Plan
  const alloc = snap.bot_insight && snap.bot_insight.portfolio_allocation;
  const allocBody = $("alloc-10k-tbody");
  if (allocBody && alloc && Array.isArray(alloc.tiers)) {
    const badgeEl = $("alloc-summary-badge");
    if (badgeEl) {
      badgeEl.textContent = `Vốn $${fmtNum(alloc.total_capital_usd || 10000, 0)} · Đòn bẩy ${alloc.avg_leverage || "2.3x"} (Trần ${alloc.leverage_range || "2x-3x"}) · Sức mua $${fmtNum(alloc.max_notional_portfolio_usd || 23400, 0)} · Heat $${fmtNum(alloc.max_open_heat_usd || 1200, 0)}`;
    }
    allocBody.innerHTML = alloc.tiers
      .map((t) => `
        <tr>
          <td><strong>${escapeHtml(t.tier)}</strong></td>
          <td>${strategyBadgeHtml(t.strategy)} <span style="margin-left:6px">${escapeHtml(t.label)}</span></td>
          <td class="mono">${escapeHtml(t.timeframe)}</td>
          <td class="num mono">${fmtNum(t.pct, 0)}%</td>
          <td class="num mono"><strong>$${fmtNum(t.budget_usd, 0)}</strong></td>
          <td class="num mono"><span class="badge badge-accent">${escapeHtml(t.leverage || "2.5x")}</span></td>
          <td class="num mono"><strong>$${fmtNum(t.max_buying_power_usd || t.budget_usd, 0)}</strong></td>
          <td class="num mono">${t.risk_per_trade_usd > 0 ? "$" + fmtNum(t.risk_per_trade_usd, 0) : "--"}</td>
          <td class="num mono">${t.max_positions > 0 ? t.max_positions : "--"}</td>
          <td class="muted">${escapeHtml(t.backtest_note)}</td>
        </tr>
      `)
      .join("");
  }

  const syncBadge = $("sheet-sync-badge");
  if (syncBadge) {
    const ss = snap.sheet_sync || {};
    const mins = Math.max(1, Math.round((ss.interval_sec || 600) / 60));
    if (!ss.configured) {
      syncBadge.className = "badge badge-amber";
      syncBadge.textContent = "Google Sheet: Chưa cấu hình Webhook";
    } else if (ss.last_error) {
      syncBadge.className = "badge badge-bear";
      syncBadge.textContent = `Google Sheet: Lỗi đồng bộ (${ss.last_error.slice(0, 48)})`;
    } else if (ss.last_sync_at) {
      syncBadge.className = "badge badge-bull";
      syncBadge.textContent = `Google Sheet: Đã lưu lúc ${ss.last_sync_at.slice(11, 19) || ss.last_sync_at} (${ss.last_synced_count || 0} lệnh · tự động mỗi ${mins}p)`;
    } else {
      syncBadge.className = "badge badge-accent";
      syncBadge.textContent = `Google Sheet: Bật tự động mỗi ${mins}p (đang chờ lượt lưu đầu)`;
    }
  }

  const tbody = $("journal-tbody");
  const orders = snap.all_orders || [];
  if (orders.length === 0) {
    tbody.innerHTML = `<tr><td colspan="14" class="empty-cell">Chưa có lệnh nào trong cơ sở dữ liệu nội bộ.</td></tr>`;
    return;
  }

  tbody.innerHTML = orders
    .map((o) => {
      const liveEval = activeById[Number(o.id)];
      let exitHtml = fmtPrice(o.exit_price, o.symbol);
      let pnlVal = o.pnl_usd;
      let pnlHtml = `<span class="muted">--</span>`;
      if (o.status === "Đang mở") {
        let liveP = liveEval ? liveEval.live_price : state.livePrices[o.symbol];
        let livePnl = liveEval ? liveEval.unrealized_pnl_usd : null;
        let liveR = liveEval ? liveEval.unrealized_r : null;
        if ((livePnl === null || livePnl === undefined) && liveP && o.capital_usd && o.entry > 0) {
          const isShort = String(o.direction || "").toLowerCase().includes("short");
          const move = isShort ? o.entry - liveP : liveP - o.entry;
          livePnl = o.capital_usd * (move / o.entry) + Number(o.realized_partial_pnl || 0);
          const slDist = Math.abs(o.entry - o.sl);
          liveR = slDist > 0 ? move / slDist : null;
        }
        if (liveP) {
          exitHtml = `<span class="muted" title="Giá Live hiện tại">${fmtPrice(liveP, o.symbol)}</span>`;
        }
        if (livePnl !== null && livePnl !== undefined) {
          pnlVal = livePnl;
          const rTxt = liveR !== null && liveR !== undefined ? ` (${liveR >= 0 ? "+" : ""}${fmtNum(liveR, 2)}R)` : "";
          const lockedTxt = Boolean(o.tp1_hit) && Number(o.realized_partial_pnl || 0) !== 0
            ? `<div class="pos" style="font-size:10.5px">Đã khóa TP1: ${fmtSignedUsd(o.realized_partial_pnl)}</div>`
            : "";
          pnlHtml = `<strong class="${clsSign(livePnl)}">${fmtSignedUsd(livePnl)}</strong><span class="pnl-live-tag">Live</span><div class="muted" style="font-size:10.5px">${rTxt.trim()}</div>${lockedTxt}`;
        }
      } else if (pnlVal !== null && pnlVal !== undefined) {
        pnlHtml = `<strong class="${clsSign(pnlVal)}">${fmtSignedUsd(pnlVal)}</strong>`;
      }
      const tp1BadgeHtml = o.status === "Đang mở" && Boolean(o.tp1_hit)
        ? `<span class="badge badge-bull" style="margin-left:4px" title="Đã chốt 50% tại TP1 và dời SL về Hòa vốn">TP1 50%</span>`
        : "";
      return `
      <tr>
        <td class="mono muted">#${o.id}</td>
        <td class="mono muted">${escapeHtml(o.order_time)}</td>
        <td><strong>${escapeHtml(o.symbol)}</strong></td>
        <td>${strategyBadgeHtml(o.strategy)}</td>
        <td class="mono" title="${escapeHtml(o.note || "")}">${escapeHtml(formatTimeframeNoteClient(o.timeframe))}</td>
        <td>${escapeHtml(o.direction)}</td>
        <td><span class="badge ${o.status === "Đang mở" ? "badge-accent" : o.status === "Chốt lời" ? "badge-bull" : o.status === "Cắt lỗ" ? "badge-bear" : "badge-neutral"}">${escapeHtml(o.status)}</span>${tp1BadgeHtml}</td>
        <td class="num mono">${fmtPrice(o.entry, o.symbol)}</td>
        <td class="num mono">${fmtPrice(o.sl, o.symbol)}</td>
        <td class="num mono muted">${fmtPrice(o.tp1, o.symbol)} / ${fmtPrice(o.tp2, o.symbol)}</td>
        <td class="num mono">${o.capital_usd ? "$" + fmtNum(o.capital_usd, 0) : "--"}</td>
        <td class="num mono">${exitHtml}</td>
        <td class="num mono ${clsSign(pnlVal)}">${pnlHtml}</td>
        <td>
          <button type="button" class="btn btn-secondary btn-sm" data-j-edit="${o.id}">Sửa</button>
          <button type="button" class="btn btn-danger btn-sm" data-j-del="${o.id}">Xóa</button>
        </td>
      </tr>
    `;
    })
    .join("");

  tbody.querySelectorAll("[data-j-edit]").forEach((b) => b.addEventListener("click", () => openEditOrderModal(Number(b.dataset.jEdit))));
  tbody.querySelectorAll("[data-j-del]").forEach((b) => b.addEventListener("click", () => deleteOrder(Number(b.dataset.jDel))));

  // Render auto-execution events log
  const evBody = $("exec-events-tbody");
  const events = snap.execution_events || [];
  if (events.length === 0) {
    evBody.innerHTML = `<tr><td colspan="6" class="empty-cell">Chưa có sự kiện khớp/chốt tự động nào.</td></tr>`;
  } else {
    const labelMap = {
      AUTO_FILL: ["Khớp Entry", "badge-accent"],
      AUTO_TP1_50PCT: ["Chốt 50% TP1 + BE", "badge-bull"],
      AUTO_TP2: ["Chốt lời TP2", "badge-bull"],
      AUTO_BE_CLOSE: ["Đóng hòa vốn", "badge-amber"],
      AUTO_SL: ["Cắt lỗ SL", "badge-bear"],
      AUTO_SOFT_SL: ["Auto Soft SL", "badge-amber"],
      TELEGRAM_CLOSE: ["Telegram Chốt lệnh", "badge-bull"],
      TELEGRAM_SOFT_SL: ["Telegram Soft SL", "badge-amber"],
      TELEGRAM_TP1_50PCT: ["Telegram Chốt 50% TP1", "badge-bull"],
      TELEGRAM_FILL: ["Telegram Khớp lệnh", "badge-accent"],
      TELEGRAM_CANCEL: ["Telegram Hủy lệnh", "badge-neutral"],
      AUTO_SIGNAL_OPEN: ["Bot 4H mở", "badge-accent"],
      AUTO_SIGNAL_SHORT: ["Bot 15p-1H mở", "badge-accent"],
      AUTO_SIGNAL_FIVE: ["Bot 5PP mở", "badge-bull"],
      AUTO_TRAIL_PENDING: ["Dời Limit EMA7", "badge-amber"],
      AUTO_TRAIL_TREND_SL: ["Trailing SL 1D", "badge-bull"],
      AUTO_SCALE_IN_40: ["Nạp 40% Cụm nến", "badge-bull"],
      SOFT_SL_WARNING: ["Cảnh báo Soft SL", "badge-bear"],
      SPOT_DCA_ALERT: ["Spot DCA BTC", "badge-bull"],
    };
    evBody.innerHTML = events
      .map((ev) => {
        const [lbl, cls] = labelMap[ev.event_type] || [ev.event_type, "badge-neutral"];
        const pnlTxt = ev.pnl_usd !== null && ev.pnl_usd !== undefined ? `${ev.pnl_usd >= 0 ? "+" : "-"}$${fmtNum(Math.abs(ev.pnl_usd), 2)}` : "--";
        return `
          <tr>
            <td class="mono muted">${escapeHtml(ev.event_time)}</td>
            <td><strong>${escapeHtml(ev.symbol)}</strong> <span class="muted">#${ev.order_id}</span></td>
            <td><span class="badge ${cls}">${escapeHtml(lbl)}</span></td>
            <td class="num mono">${fmtPrice(ev.price, ev.symbol)}</td>
            <td class="num mono ${clsSign(ev.pnl_usd)}">${pnlTxt}</td>
            <td class="muted">${escapeHtml(ev.detail)}</td>
          </tr>
        `;
      })
      .join("");
  }

  // Sync Auto-Trade toggle checkboxes
  if (snap.settings) {
    if ($("chk-auto-execute")) $("chk-auto-execute").checked = Boolean(snap.settings.auto_execute);
    if ($("chk-auto-soft-sl")) $("chk-auto-soft-sl").checked = Boolean(snap.settings.auto_soft_sl ?? true);
    if ($("chk-auto-trail")) $("chk-auto-trail").checked = Boolean(snap.settings.auto_trail_pending ?? true);
    if ($("chk-auto-five-strategies")) {
      $("chk-auto-five-strategies").checked = Boolean(snap.settings.auto_five_strategies ?? true);
    }
    if ($("chk-auto-signal")) $("chk-auto-signal").checked = Boolean(snap.settings.auto_signal_bot);
    if ($("chk-auto-short")) $("chk-auto-short").checked = Boolean(snap.settings.auto_short_bot);
  }
}

async function selectAsset(symbol) {
  state.selectedSymbol = symbol;
  state.hoverCandleIdx = null;
  updateBrowserTabTitle(symbol);
  const quickSel = $("quick-jump-select");
  if (quickSel) quickSel.value = symbol;
  document.querySelectorAll("#overview-tbody tr[data-symbol]").forEach((tr) => {
    tr.classList.toggle("selected", tr.dataset.symbol === symbol);
  });
  document.querySelectorAll("[data-rank-symbol]").forEach((el) => {
    el.classList.toggle("selected", el.dataset.rankSymbol === symbol);
  });
  try {
    const res = await fetch(`/api/asset/${encodeURIComponent(symbol)}`);
    if (res.status === 401) {
      window.location.replace("/login");
      return;
    }
    if (!res.ok) return;
    state.assetDetail = await res.json();
    renderDetailDrawer();
  } catch (_) {}
}

function renderPriceLadder(summary, price, sym) {
  const el = $("price-ladder");
  if (!summary || !summary.support_near || !summary.resistance_near || !price) {
    el.hidden = true;
    return;
  }
  const sup = Number(summary.support_near);
  const res = Number(summary.resistance_near);
  const lo = Math.min(sup, price) * 0.995;
  const hi = Math.max(res, price) * 1.005;
  const span = Math.max(hi - lo, 0.0001);
  const posPct = Math.max(2, Math.min(98, ((price - lo) / span) * 100));

  el.hidden = false;
  el.innerHTML = `
    <div class="ladder-labels mono">
      <span class="pos">Hỗ trợ gần: <strong>${fmtPrice(sup, sym)}</strong></span>
      <span>Hiện tại: <strong>${fmtPrice(price, sym)}</strong> (TP1: ${fmtPrice(summary.tp1_price, sym)} | TP2: ${fmtPrice(summary.tp2_price, sym)})</span>
      <span class="neg">Kháng cự gần: <strong>${fmtPrice(res, sym)}</strong></span>
    </div>
    <div class="ladder-track">
      <div class="ladder-pin" style="left:${posPct.toFixed(1)}%" title="Giá hiện tại ${fmtPrice(price, sym)}"></div>
    </div>
  `;
}

function renderDetailDrawer() {
  const detail = state.assetDetail;
  if (!detail) return;
  const sym = detail.symbol;
  const tfData = (detail.timeframes || {})[state.selectedTf];
  const price = state.livePrices[sym] ?? detail.live_price;
  const summ = detail.summary;

  $("drawer-symbol").textContent = `${sym} — ${summ ? summ.name : ""}`;
  $("drawer-price").textContent = `${fmtPrice(price, sym)} ${summ ? summ.currency : ""}`;
  const chgEl = $("drawer-chg");
  if (summ && summ.change_1d_pct !== null && summ.change_1d_pct !== undefined) {
    chgEl.textContent = `1D ${fmtPct(summ.change_1d_pct)}`;
    chgEl.className = `mono drawer-chg ${clsSign(summ.change_1d_pct)}`;
  } else {
    chgEl.textContent = "";
  }
  $("btn-quick-order").hidden = !summ;
  if ($("btn-ai-asset")) $("btn-ai-asset").hidden = !summ;

  const stEl = $("drawer-state");
  if (tfData && tfData.market_state) {
    stEl.hidden = false;
    stEl.textContent = tfData.market_state;
    stEl.className = `badge ${tfData.market_state.includes("24/7") || tfData.market_state === "REGULAR" ? "badge-bull" : "badge-accent"}`;
  } else {
    stEl.hidden = true;
  }

  renderPriceLadder(summ, price, sym);

  if (!tfData) {
    $("chart-meta-note").textContent = `Không có dữ liệu khung ${state.selectedTf}`;
    $("indicator-strip").innerHTML = "";
    return;
  }

  $("chart-meta-note").textContent = `${tfData.timeframe} | ${tfData.candle_time_local} (${tfData.candle_status}) | ${tfData.source}`;
  drawCandlestickAndRsi(tfData, sym);

  const items = [
    ["Điểm khung", `${tfData.tf_score >= 0 ? "+" : ""}${fmtNum(tfData.tf_score, 1)}`, clsSign(tfData.tf_score)],
    ["RSI (14)", `${fmtNum(tfData.rsi14, 1)} (${tfData.rsi_status})`, ""],
    ["MACD", tfData.macd_state || "--", ""],
    ["Xếp lớp MA", tfData.ma_alignment || "--", ""],
    ["Cấu trúc giá", tfData.structure || "--", ""],
    ["Mẫu hình nến", tfData.candle_pattern || "--", ""],
    ["ATR (14) %", `${fmtNum(tfData.atr_pct, 2)}%`, ""],
    ["ADX (14)", fmtNum(tfData.adx14, 1), ""],
    ["S1 / R1", `${fmtPrice(tfData.s1, sym)} / ${fmtPrice(tfData.r1, sym)}`, ""],
    ["TRAMA (99)", tfData.trama ? `${fmtPrice(tfData.trama, sym)} (${tfData.trama_state || ""})` : "--", ""],
    ["S/R Breaks (LuxAlgo)", `${tfData.sr_support ? fmtPrice(tfData.sr_support, sym) : "--"} / ${tfData.sr_resistance ? fmtPrice(tfData.sr_resistance, sym) : "--"} · ${tfData.sr_break_signal || "Trong biên"}`, ""],
    ["Vol Osc (5/10)", tfData.vol_osc_pct !== null && tfData.vol_osc_pct !== undefined ? `${tfData.vol_osc_pct >= 0 ? "+" : ""}${fmtNum(tfData.vol_osc_pct, 1)}%` : "--", tfData.vol_osc_pct > 20 ? "pos" : ""],
    ["Trigger 1H", summ ? summ.trigger_1h : "--", ""],
  ];

  $("indicator-strip").innerHTML = items
    .map(
      ([label, val, cls]) => `
      <div class="ind-box">
        <span>${escapeHtml(label)}</span>
        <strong class="mono ${cls}">${escapeHtml(val)}</strong>
      </div>
    `
    )
    .join("");
}

function updateChartHud(candles, idx, sym) {
  const hud = $("chart-hud");
  if (!candles || candles.length === 0) {
    hud.textContent = "Chưa có dữ liệu nến.";
    return;
  }
  const c = candles[idx !== null && idx >= 0 && idx < candles.length ? idx : candles.length - 1];
  const chg = c.open > 0 ? ((c.close - c.open) / c.open) * 100 : 0;
  hud.innerHTML =
    `<span class="muted">${escapeHtml(c.time)}</span> ` +
    `O <strong>${fmtPrice(c.open, sym)}</strong> ` +
    `H <strong class="pos">${fmtPrice(c.high, sym)}</strong> ` +
    `L <strong class="neg">${fmtPrice(c.low, sym)}</strong> ` +
    `C <strong class="${clsSign(chg)}">${fmtPrice(c.close, sym)} (${fmtPct(chg)})</strong> ` +
    `| Vol <strong>${fmtNum(c.volume, 0)}</strong>` +
    (c.ema20 ? ` | EMA20 <span style="color:#38bdf8">${fmtPrice(c.ema20, sym)}</span>` : "") +
    (c.trama ? ` | TRAMA <span style="color:#c084fc">${fmtPrice(c.trama, sym)}</span>` : "") +
    (c.rsi14 ? ` | RSI <span style="color:#a78bfa">${fmtNum(c.rsi14, 1)}</span>` : "");
}

function drawCandlestickAndRsi(tfData, sym) {
  const canvas = $("candle-canvas");
  const rsiCanvas = $("rsi-canvas");
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  const width = Math.max(320, rect.width);
  const height = 250;
  canvas.width = Math.round(width * dpr);
  canvas.height = Math.round(height * dpr);
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, width, height);

  const candles = (tfData.candles || []).slice(-48);
  updateChartHud(candles, state.hoverCandleIdx, sym);
  if (candles.length === 0) {
    ctx.fillStyle = "#94a3b8";
    ctx.font = "13px Plus Jakarta Sans, sans-serif";
    ctx.fillText("Chưa có dữ liệu nến cho khung thời gian này.", 16, 40);
    return;
  }

  const padL = 10;
  const padR = 72;
  const padT = 12;
  const padB = 24;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;
  const pricePlotH = plotH * 0.82;
  const volTopY = padT + pricePlotH + 4;
  const volH = plotH - pricePlotH - 4;

  let minP = Infinity;
  let maxP = -Infinity;
  let maxVol = 0;
  for (const c of candles) {
    minP = Math.min(minP, c.low);
    maxP = Math.max(maxP, c.high);
    maxVol = Math.max(maxVol, c.volume || 0);
    if (c.ema20) {
      minP = Math.min(minP, c.ema20);
      maxP = Math.max(maxP, c.ema20);
    }
    if (c.ema50) {
      minP = Math.min(minP, c.ema50);
      maxP = Math.max(maxP, c.ema50);
    }
    if (c.trama) {
      minP = Math.min(minP, c.trama);
      maxP = Math.max(maxP, c.trama);
    }
  }
  const span = Math.max(maxP - minP, minP * 0.004 || 1);
  minP -= span * 0.06;
  maxP += span * 0.06;

  const yOf = (p) => padT + ((maxP - p) / (maxP - minP)) * pricePlotH;
  const stepX = plotW / candles.length;
  const bodyW = Math.max(3, Math.min(12, stepX * 0.62));
  state.lastChartGeom = { padL, plotW, stepX, candles, sym, tfData };

  // Horizontal grid + price scale
  ctx.strokeStyle = "#232830";
  ctx.lineWidth = 1;
  ctx.fillStyle = "#848e9c";
  ctx.font = "11px JetBrains Mono, monospace";
  const gridSteps = 4;
  for (let i = 0; i <= gridSteps; i++) {
    const p = maxP - ((maxP - minP) * i) / gridSteps;
    const y = Math.round(yOf(p)) + 0.5;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(width - padR, y);
    ctx.stroke();
    ctx.fillText(fmtPrice(p, sym), width - padR + 6, y + 4);
  }

  // S1 / R1 dashed reference levels
  const drawRefLine = (val, color, label, below = false, labelOffsetX = 4) => {
    if (!val || val < minP || val > maxP) return;
    const y = yOf(val);
    ctx.save();
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = color;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(width - padR, y);
    ctx.stroke();
    ctx.fillStyle = color;
    ctx.fillText(label, padL + labelOffsetX, below ? y + 11 : y - 4);
    ctx.restore();
  };
  drawRefLine(tfData.r1, "rgba(246, 70, 93, 0.72)", `R1 ${fmtPrice(tfData.r1, sym)}`, false, 4);
  drawRefLine(tfData.s1, "rgba(14, 203, 129, 0.72)", `S1 ${fmtPrice(tfData.s1, sym)}`, true, 4);
  drawRefLine(tfData.sr_resistance, "rgba(251, 113, 133, 0.85)", `LuxRes ${fmtPrice(tfData.sr_resistance, sym)}`, false, 118);
  drawRefLine(tfData.sr_support, "rgba(45, 212, 191, 0.85)", `LuxSup ${fmtPrice(tfData.sr_support, sym)}`, true, 118);

  // Volume Histogram + Candlesticks
  candles.forEach((c, idx) => {
    const cx = padL + idx * stepX + stepX / 2;
    const isUp = c.close >= c.open;
    const color = isUp ? "#0ecb81" : "#f6465d";

    if (maxVol > 0 && c.volume > 0) {
      const vh = Math.max(1.5, (c.volume / maxVol) * volH);
      ctx.fillStyle = isUp ? "rgba(14, 203, 129, 0.28)" : "rgba(246, 70, 93, 0.28)";
      ctx.fillRect(cx - bodyW / 2, volTopY + (volH - vh), bodyW, vh);
    }

    ctx.strokeStyle = color;
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    ctx.moveTo(cx, yOf(c.high));
    ctx.lineTo(cx, yOf(c.low));
    ctx.stroke();

    const yO = yOf(c.open);
    const yC = yOf(c.close);
    const top = Math.min(yO, yC);
    const h = Math.max(1.5, Math.abs(yC - yO));
    ctx.fillStyle = color;
    ctx.fillRect(cx - bodyW / 2, top, bodyW, h);
  });

  // EMA lines
  const drawLine = (key, color) => {
    ctx.beginPath();
    let started = false;
    candles.forEach((c, idx) => {
      const v = c[key];
      if (v === null || v === undefined) return;
      const x = padL + idx * stepX + stepX / 2;
      const y = yOf(v);
      if (!started) {
        ctx.moveTo(x, y);
        started = true;
      } else {
        ctx.lineTo(x, y);
      }
    });
    if (started) {
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.5;
      ctx.stroke();
    }
  };
  drawLine("ema20", "#38bdf8");
  drawLine("ema50", "#e6a832");
  drawLine("trama", "#c084fc");

  // Hover crosshair
  if (state.hoverCandleIdx !== null && state.hoverCandleIdx >= 0 && state.hoverCandleIdx < candles.length) {
    const c = candles[state.hoverCandleIdx];
    const cx = padL + state.hoverCandleIdx * stepX + stepX / 2;
    const cy = yOf(c.close);
    ctx.save();
    ctx.setLineDash([3, 3]);
    ctx.strokeStyle = "rgba(148, 163, 184, 0.55)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(cx, padT);
    ctx.lineTo(cx, height - padB);
    ctx.moveTo(padL, cy);
    ctx.lineTo(width - padR, cy);
    ctx.stroke();
    ctx.restore();
  }

  // Time labels along bottom
  ctx.fillStyle = "#94a3b8";
  ctx.font = "10.5px JetBrains Mono, monospace";
  const labelCount = Math.min(5, candles.length);
  for (let i = 0; i < labelCount; i++) {
    const idx = Math.floor((i * (candles.length - 1)) / Math.max(1, labelCount - 1));
    const c = candles[idx];
    const x = padL + idx * stepX;
    ctx.fillText(c.time.slice(5), Math.min(x, width - padR - 64), height - 6);
  }

  // Dedicated RSI(14) sub-canvas
  const rHeight = 68;
  rsiCanvas.width = Math.round(width * dpr);
  rsiCanvas.height = Math.round(rHeight * dpr);
  const rctx = rsiCanvas.getContext("2d");
  rctx.scale(dpr, dpr);
  rctx.clearRect(0, 0, width, rHeight);

  const rTop = 8;
  const rH = rHeight - 16;
  const yRsi = (v) => rTop + ((100 - v) / 100) * rH;

  // 30-70 band shading
  rctx.fillStyle = "rgba(167, 139, 250, 0.07)";
  rctx.fillRect(padL, yRsi(70), plotW, yRsi(30) - yRsi(70));

  [70, 50, 30].forEach((lvl) => {
    const y = Math.round(yRsi(lvl)) + 0.5;
    rctx.save();
    rctx.setLineDash(lvl === 50 ? [2, 3] : [4, 4]);
    rctx.strokeStyle = lvl === 70 ? "rgba(240,93,94,0.45)" : lvl === 30 ? "rgba(34,197,139,0.45)" : "#273142";
    rctx.beginPath();
    rctx.moveTo(padL, y);
    rctx.lineTo(width - padR, y);
    rctx.stroke();
    rctx.restore();
    rctx.fillStyle = "#94a3b8";
    rctx.font = "10px JetBrains Mono, monospace";
    rctx.fillText(String(lvl), width - padR + 6, y + 3);
  });

  rctx.beginPath();
  let rStart = false;
  candles.forEach((c, idx) => {
    if (c.rsi14 === null || c.rsi14 === undefined) return;
    const x = padL + idx * stepX + stepX / 2;
    const y = yRsi(c.rsi14);
    if (!rStart) {
      rctx.moveTo(x, y);
      rStart = true;
    } else {
      rctx.lineTo(x, y);
    }
  });
  if (rStart) {
    rctx.strokeStyle = "#a78bfa";
    rctx.lineWidth = 1.6;
    rctx.stroke();
  }
}

function applyLivePriceTick(sym, price) {
  const prev = state.livePrices[sym];
  state.prevPrices[sym] = prev;
  state.livePrices[sym] = price;

  const cells = document.querySelectorAll(`[data-price-cell="${sym}"]`);
  cells.forEach((cell) => {
    const pfx = cell.dataset.prefix || "";
    cell.textContent = `${pfx}${fmtPrice(price, sym)}`;
    if (prev !== undefined && price !== prev) {
      cell.classList.remove("flash-up", "flash-down");
      void cell.offsetWidth;
      cell.classList.add(price > prev ? "flash-up" : "flash-down");
    }
  });

  if (state.selectedSymbol === sym) {
    updateBrowserTabTitle(sym, price);
    if (state.assetDetail) {
      $("drawer-price").textContent = `${fmtPrice(price, sym)} ${state.assetDetail.summary ? state.assetDetail.summary.currency : ""}`;
      renderPriceLadder(state.assetDetail.summary, price, sym);
    }
  }
  $("price-time").textContent = new Date().toTimeString().slice(0, 8);
}

function connectBinanceFuturesWS() {
  const streams = Object.keys(BINANCE_FUTURES_STREAMS)
    .map((s) => `${s.toLowerCase()}@miniTicker`)
    .join("/");
  let ws;
  try {
    ws = new WebSocket(`wss://fstream.binance.com/stream?streams=${streams}`);
  } catch (_) {
    return;
  }
  ws.onopen = () => {
    state.wsFuturesConnected = true;
    updateConnStatus();
  };
  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      const d = msg.data;
      if (!d || !d.s || !d.c) return;
      const sym = BINANCE_FUTURES_STREAMS[d.s];
      if (!sym) return;
      applyLivePriceTick(sym, Number(d.c));
      if (state.snapshot && state.snapshot.active_orders && state.snapshot.active_orders.some((o) => o.symbol === sym)) {
        renderOrdersAndHeat();
      }
    } catch (_) {}
  };
  ws.onclose = () => {
    state.wsFuturesConnected = false;
    updateConnStatus();
    setTimeout(connectBinanceFuturesWS, 5000);
  };
  ws.onerror = () => ws.close();
}

function connectBinanceWS() {
  const streams = Object.keys(BINANCE_STREAMS)
    .map((s) => `${s.toLowerCase()}@miniTicker`)
    .join("/");
  let ws;
  try {
    ws = new WebSocket(`wss://stream.binance.com:9443/stream?streams=${streams}`);
  } catch (_) {
    return;
  }
  ws.onopen = () => {
    state.wsConnected = true;
    updateConnStatus();
  };
  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      const d = msg.data;
      if (!d || !d.s || !d.c) return;
      const sym = BINANCE_STREAMS[d.s];
      if (!sym) return;
      applyLivePriceTick(sym, Number(d.c));
      if (state.snapshot && state.snapshot.active_orders && state.snapshot.active_orders.some((o) => o.symbol === sym)) {
        renderOrdersAndHeat();
      }
    } catch (_) {}
  };
  ws.onclose = () => {
    state.wsConnected = false;
    updateConnStatus();
    setTimeout(connectBinanceWS, 5000);
  };
  ws.onerror = () => ws.close();
}

function connectSSE() {
  const es = new EventSource("/api/stream");
  es.onopen = () => {
    state.sseConnected = true;
    updateConnStatus();
  };
  es.addEventListener("tick", (ev) => {
    try {
      const data = JSON.parse(ev.data);
      const oldUpdated = state.snapshot ? state.snapshot.updated_at_local : "";
      if (data.live_prices) {
        Object.entries(data.live_prices).forEach(([sym, p]) => {
          if (isWsLive(sym)) return;
          applyLivePriceTick(sym, Number(p));
        });
      }
      if (state.snapshot) {
        const prevEventsCount = (state.snapshot.execution_events || []).length;
        state.snapshot.active_orders = data.active_orders || state.snapshot.active_orders;
        if (data.all_orders) state.snapshot.all_orders = data.all_orders;
        if (data.performance) state.snapshot.performance = data.performance;
        if (data.execution_events) state.snapshot.execution_events = data.execution_events;
        if (data.settings) state.snapshot.settings = data.settings;
        if (data.bot_insight) state.snapshot.bot_insight = data.bot_insight;
        if (data.sheet_sync) state.snapshot.sheet_sync = data.sheet_sync;
        state.snapshot.portfolio_heat = data.portfolio_heat || state.snapshot.portfolio_heat;
        state.snapshot.price_updated_at_local = data.price_updated_at_local;
        renderOrdersAndHeat();
        if (data.execution_events && data.execution_events.length > prevEventsCount && data.execution_events[0]) {
          const newest = data.execution_events[0];
          showToast(`⚡ ${newest.symbol}: ${newest.detail}`);
        }
      }
      if (data.updated_at_local && data.updated_at_local !== oldUpdated) {
        loadSnapshot();
      }
    } catch (_) {}
  });
  es.onerror = () => {
    state.sseConnected = false;
    updateConnStatus();
  };
}

async function loadSnapshot() {
  try {
    const res = await fetch("/api/snapshot");
    if (res.status === 401) {
      window.location.replace("/login");
      return;
    }
    if (!res.ok) return;
    const snap = await res.json();
    state.snapshot = snap;
    Object.entries(snap.live_prices || {}).forEach(([sym, p]) => {
      if (!isWsLive(sym)) {
        state.livePrices[sym] = Number(p);
      }
    });
    renderTopHeader();
    renderHeatmap();
    renderOverviewTable();
    renderShortTable();
    renderMacroAndDeriv();
    renderOrdersAndHeat();
    if (state.selectedSymbol) {
      selectAsset(state.selectedSymbol);
    }
  } catch (_) {
    showToast("Không tải được dữ liệu từ máy chủ.");
  }
}

/* Modal & Order CRUD */
function openAddOrderModal(prefillSummary = null) {
  $("modal-title").textContent = prefillSummary ? `Đặt lệnh nhanh — ${prefillSummary.symbol}` : "Thêm lệnh giao dịch";
  $("f-id").value = "";
  $("order-form").reset();
  const sym = prefillSummary ? prefillSummary.symbol : state.selectedSymbol || "BTC";
  $("f-symbol").value = sym;
  const live = state.livePrices[sym] ?? (prefillSummary ? prefillSummary.current_price : null);
  if (live) $("f-entry").value = live;
  if (prefillSummary) {
    const isLong = prefillSummary.weighted_score >= 0;
    $("f-direction").value = isLong ? "Long / Theo xu hướng 4H" : "Short / Theo xu hướng 4H";
    if (prefillSummary.suggested_sl_pct && live) {
      const ratio = prefillSummary.suggested_sl_pct / 100;
      const slPrice = isLong ? live * (1 - ratio) : live * (1 + ratio);
      $("f-sl").value = Number(slPrice.toFixed(sym === "FPT" ? 0 : 2));
    }
    if (prefillSummary.tp1_price) $("f-tp1").value = prefillSummary.tp1_price;
    if (prefillSummary.tp2_price) $("f-tp2").value = prefillSummary.tp2_price;
    if (prefillSummary.suggested_position_usd) $("f-capital").value = prefillSummary.suggested_position_usd;
  }
  $("order-modal").showModal();
}

function openEditOrderModal(orderId) {
  const o = (state.snapshot?.all_orders || []).find((item) => item.id === orderId);
  if (!o) return;
  $("modal-title").textContent = `Cập nhật lệnh #${o.id} (${o.symbol})`;
  $("f-id").value = o.id;
  $("f-symbol").value = o.symbol;
  const tfSel = $("f-timeframe");
  if (tfSel) {
    const tfVal = o.timeframe || "4H";
    tfSel.value = Array.from(tfSel.options).some((opt) => opt.value === tfVal) ? tfVal : "4H";
  }
  $("f-direction").value = o.direction || "";
  if ($("f-strategy")) {
    const stSel = $("f-strategy");
    const stVal = String(o.strategy || "MANUAL").toUpperCase();
    stSel.value = Array.from(stSel.options).some((opt) => opt.value === stVal) ? stVal : "MANUAL";
  }
  $("f-status").value = o.status || "Đang mở";
  $("f-entry").value = o.entry ?? "";
  $("f-sl").value = o.sl ?? "";
  $("f-tp1").value = o.tp1 ?? "";
  $("f-tp2").value = o.tp2 ?? "";
  $("f-capital").value = o.capital_usd ?? "";
  $("f-exit").value = o.exit_price ?? (state.livePrices[o.symbol] || "");
  $("f-note").value = o.note || "";
  $("order-modal").showModal();
}

async function saveOrderForm(ev) {
  ev.preventDefault();
  const id = $("f-id").value;
  const payload = {
    symbol: $("f-symbol").value,
    timeframe: $("f-timeframe").value,
    direction: $("f-direction").value,
    strategy: $("f-strategy") ? $("f-strategy").value : "MANUAL",
    status: $("f-status").value,
    entry: Number($("f-entry").value),
    sl: Number($("f-sl").value),
    tp1: $("f-tp1").value ? Number($("f-tp1").value) : null,
    tp2: $("f-tp2").value ? Number($("f-tp2").value) : null,
    capital_usd: $("f-capital").value ? Number($("f-capital").value) : null,
    exit_price: $("f-exit").value ? Number($("f-exit").value) : null,
    note: $("f-note").value,
  };
  const url = id ? `/api/orders/${id}` : "/api/orders";
  const method = id ? "PATCH" : "POST";
  const res = await fetch(url, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    showToast(err.detail || "Không lưu được lệnh.");
    return;
  }
  $("order-modal").close();
  showToast(id ? "Đã cập nhật lệnh." : "Đã thêm lệnh mới.");
  await loadSnapshot();
}

async function deleteOrder(orderId) {
  const res = await fetch(`/api/orders/${orderId}`, { method: "DELETE" });
  if (res.ok) {
    showToast(`Đã xóa lệnh #${orderId}.`);
    await loadSnapshot();
  }
}

/* Bind UI Events */
document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b === btn);
      b.setAttribute("aria-selected", b === btn ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `panel-${btn.dataset.tab}`);
    });
    $("filter-bar").style.display = btn.dataset.tab === "overview" || btn.dataset.tab === "short" ? "flex" : "none";
  });
});

document.querySelectorAll(".pill-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.categoryFilter = btn.dataset.cat;
    state.rankFilters = { hot: btn.dataset.cat, gain: btn.dataset.cat, lose: btn.dataset.cat };
    ["hot", "gain", "lose"].forEach((k) => {
      const sel = $(`rank-cat-${k}`);
      if (sel) sel.value = btn.dataset.cat;
    });
    document.querySelectorAll(".pill-btn").forEach((b) => b.classList.toggle("active", b === btn));
    renderHeatmap();
    renderOverviewTable();
    renderShortTable();
  });
});

["hot", "gain", "lose"].forEach((k) => {
  const sel = $(`rank-cat-${k}`);
  if (sel) {
    sel.addEventListener("change", (ev) => {
      state.rankFilters[k] = ev.target.value;
      renderRankingsAndBreadth();
    });
  }
});

function handleSearchInput(val) {
  state.searchQuery = val;
  const clr = $("btn-clear-search");
  if (clr) clr.hidden = !val.trim();
  renderHeatmap();
  renderOverviewTable();
  renderShortTable();

  const raw = val.trim().toUpperCase();
  const sym = raw.includes("—") ? raw.split("—")[0].trim() : raw;
  const all = (state.snapshot && state.snapshot.summaries) || [];
  const exact = all.find((s) => s.symbol.toUpperCase() === sym);
  if (exact && exact.symbol !== state.selectedSymbol) {
    selectAsset(exact.symbol);
  }
}

$("search-input").addEventListener("input", (ev) => {
  handleSearchInput(ev.target.value);
});

$("search-input").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") {
    ev.preventDefault();
    const all = (state.snapshot && state.snapshot.summaries) || [];
    const matches = getFilteredSummaries(all);
    if (matches.length > 0) {
      selectAsset(matches[0].symbol);
    }
  }
});

if ($("btn-clear-search")) {
  $("btn-clear-search").addEventListener("click", () => {
    $("search-input").value = "";
    handleSearchInput("");
    $("search-input").focus();
  });
}

if ($("quick-jump-select")) {
  $("quick-jump-select").addEventListener("change", (ev) => {
    if (ev.target.value) {
      selectAsset(ev.target.value);
    }
  });
}

$("sort-select").addEventListener("change", (ev) => {
  state.sortBy = ev.target.value;
  renderHeatmap();
  renderOverviewTable();
  renderShortTable();
});

document.querySelectorAll(".tf-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.selectedTf = btn.dataset.tf;
    state.hoverCandleIdx = null;
    document.querySelectorAll(".tf-btn").forEach((b) => b.classList.toggle("active", b === btn));
    renderDetailDrawer();
  });
});

// Interactive crosshair on candlestick canvas
$("candle-canvas").addEventListener("mousemove", (ev) => {
  const g = state.lastChartGeom;
  if (!g || !g.candles.length) return;
  const rect = ev.target.getBoundingClientRect();
  const x = ev.clientX - rect.left;
  const idx = Math.floor((x - g.padL) / g.stepX);
  const clamped = Math.max(0, Math.min(g.candles.length - 1, idx));
  if (clamped !== state.hoverCandleIdx) {
    state.hoverCandleIdx = clamped;
    drawCandlestickAndRsi(g.tfData, g.sym);
  }
});

$("candle-canvas").addEventListener("mouseleave", () => {
  const g = state.lastChartGeom;
  if (!g) return;
  state.hoverCandleIdx = null;
  drawCandlestickAndRsi(g.tfData, g.sym);
});

$("btn-quick-order").addEventListener("click", () => {
  openAddOrderModal(state.assetDetail ? state.assetDetail.summary : null);
});

/* Gemini AI Live Analysis Modal */
let lastAiRawText = "";

function renderSimpleMarkdown(md) {
  const safe = escapeHtml(md || "");
  const lines = safe.split(/\r?\n/);
  const out = [];
  let inList = false;
  const fmtInline = (s) =>
    s
      .replace(/`([^`\n]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^\n*]+?)\*\*/g, "<strong>$1</strong>");

  for (const raw of lines) {
    const ln = raw.trim();
    if (!ln) {
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
      continue;
    }
    const hMatch = ln.match(/^#{1,4}\s+(.+)$/);
    if (hMatch) {
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
      out.push(`<h4>${fmtInline(hMatch[1])}</h4>`);
      continue;
    }
    const liMatch = ln.match(/^(?:[\*\-•])\s+(.+)$/);
    if (liMatch) {
      if (!inList) {
        out.push("<ul>");
        inList = true;
      }
      out.push(`<li>${fmtInline(liMatch[1])}</li>`);
      continue;
    }
    if (inList) {
      out.push("</ul>");
      inList = false;
    }
    out.push(`<p>${fmtInline(ln)}</p>`);
  }
  if (inList) out.push("</ul>");
  return out.join("") || '<div class="ai-placeholder">Không có nội dung phản hồi.</div>';
}

function populateAiScopeOptions(selectedSym = "") {
  const sel = $("ai-scope-select");
  if (!sel) return;
  const summaries = (state.snapshot && state.snapshot.summaries) || [];
  const opts = [`<option value="">Toàn thị trường (${summaries.length || 61} mã + lệnh mở)</option>`];
  summaries.forEach((s) => {
    opts.push(`<option value="${escapeHtml(s.symbol)}">${escapeHtml(s.symbol)} — ${escapeHtml(s.name)} (${s.weighted_score >= 0 ? "+" : ""}${Number(s.weighted_score || 0).toFixed(1)})</option>`);
  });
  sel.innerHTML = opts.join("");
  sel.value = selectedSym && summaries.some((s) => s.symbol === selectedSym) ? selectedSym : "";
}

async function runWebAiAnalysis(symbol = "", force = false) {
  const modal = $("ai-modal");
  const outEl = $("ai-output");
  const metaEl = $("ai-meta");
  const titleEl = $("ai-modal-title");
  const runBtn = $("btn-ai-run");
  const forceBtn = $("btn-ai-force");
  if (!modal || !outEl) return;

  const sym = (symbol || "").trim().toUpperCase();
  if (titleEl) {
    titleEl.textContent = sym ? `✦ Gemini AI soi chuyên sâu: ${sym}` : "✦ Phân tích Gemini AI — Toàn thị trường";
  }
  outEl.innerHTML = `<div class="ai-loading"><span class="ai-spinner"></span><span>Gemini AI đang đọc dữ liệu live ${sym ? `mã ${escapeHtml(sym)}` : "61 mã & lệnh mở"}...</span></div>`;
  if (metaEl) metaEl.textContent = "Đang gọi Gemini API (miễn phí)...";
  if (runBtn) runBtn.disabled = true;
  if (forceBtn) forceBtn.disabled = true;

  try {
    const res = await fetch("/api/ai/analyze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol: sym || null, force: Boolean(force) }),
    });
    if (res.status === 401) {
      window.location.replace("/login");
      return;
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      lastAiRawText = "";
      outEl.innerHTML = `<div class="ai-placeholder" style="color: var(--bear);">⚠️ ${escapeHtml(data.detail || "Không gọi được Gemini AI.")}</div>`;
      if (metaEl) metaEl.textContent = "Lỗi gọi Gemini AI · Kiểm tra hạn mức hoặc thử lại sau vài giây.";
      return;
    }
    lastAiRawText = data.text || "";
    outEl.innerHTML = renderSimpleMarkdown(lastAiRawText);
    const cacheTag = data.cached ? " · từ cache (bấm Làm mới AI để gọi mới)" : " · vừa phân tích mới";
    if (metaEl) {
      metaEl.textContent = `Model: ${data.model || "gemini"} · Lúc ${data.generated_at || "--"} GMT+7 · Hôm nay: ${data.calls_today || 1} lượt${cacheTag}`;
    }
  } catch (_) {
    lastAiRawText = "";
    outEl.innerHTML = `<div class="ai-placeholder" style="color: var(--bear);">⚠️ Mất kết nối tới máy chủ khi gọi Gemini AI.</div>`;
    if (metaEl) metaEl.textContent = "Lỗi mạng.";
  } finally {
    if (runBtn) runBtn.disabled = false;
    if (forceBtn) forceBtn.disabled = false;
  }
}

function openAiModal(symbol = "", autoRun = true) {
  const modal = $("ai-modal");
  if (!modal) return;
  populateAiScopeOptions(symbol);
  if (!modal.open) modal.showModal();
  if (autoRun) {
    runWebAiAnalysis($("ai-scope-select") ? $("ai-scope-select").value : symbol, false);
  }
}

if ($("btn-ai-analyze")) {
  $("btn-ai-analyze").addEventListener("click", () => openAiModal("", true));
}
if ($("btn-ai-asset")) {
  $("btn-ai-asset").addEventListener("click", () => openAiModal(state.selectedSymbol || "", true));
}
if ($("btn-ai-run")) {
  $("btn-ai-run").addEventListener("click", () => {
    runWebAiAnalysis($("ai-scope-select") ? $("ai-scope-select").value : "", false);
  });
}
if ($("btn-ai-force")) {
  $("btn-ai-force").addEventListener("click", () => {
    runWebAiAnalysis($("ai-scope-select") ? $("ai-scope-select").value : "", true);
  });
}
if ($("btn-ai-copy")) {
  $("btn-ai-copy").addEventListener("click", async () => {
    if (!lastAiRawText) {
      showToast("Chưa có kết quả AI để chép.");
      return;
    }
    const ok = await copyTextToClipboard(lastAiRawText);
    showToast(ok ? "Đã chép kết quả phân tích AI vào clipboard." : "Không chép được.");
  });
}
if ($("btn-ai-send-tg")) {
  $("btn-ai-send-tg").addEventListener("click", async () => {
    const btn = $("btn-ai-send-tg");
    btn.disabled = true;
    try {
      const res = await fetch("/api/ai/send-telegram", { method: "POST" });
      const data = await res.json().catch(() => ({}));
      showToast(res.ok ? data.message || "Đã gửi bản tin AI sang Telegram." : data.detail || "Không gửi được sang Telegram.");
    } finally {
      btn.disabled = false;
    }
  });
}
if ($("btn-close-ai-modal")) {
  $("btn-close-ai-modal").addEventListener("click", () => $("ai-modal").close());
}
if ($("btn-cancel-ai-modal")) {
  $("btn-cancel-ai-modal").addEventListener("click", () => $("ai-modal").close());
}

$("btn-refresh").addEventListener("click", async () => {
  const btn = $("btn-refresh");
  btn.disabled = true;
  try {
    const res = await fetch("/api/refresh", { method: "POST" });
    if (res.status === 401) {
      window.location.replace("/login");
      return;
    }
    const cnt = (state.snapshot && state.snapshot.summaries && state.snapshot.summaries.length) || 61;
    showToast(`Đang làm mới đồ thị ${cnt} tài sản & vĩ mô...`);
  } finally {
    setTimeout(() => (btn.disabled = false), 4000);
  }
});

async function copyTextToClipboard(text) {
  if (window.isSecureContext && navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (_) {}
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.top = "0";
  ta.style.left = "-9999px";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.focus();
  ta.select();
  ta.setSelectionRange(0, text.length);
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch (_) {
    ok = false;
  }
  document.body.removeChild(ta);
  return ok;
}

$("btn-copy-prompt").addEventListener("click", async () => {
  const btn = $("btn-copy-prompt");
  const origLabel = btn.dataset.origLabel || btn.textContent;
  btn.dataset.origLabel = origLabel;
  btn.disabled = true;
  btn.textContent = "Đang tạo...";
  try {
    const res = await fetch("/api/gemini-prompt");
    if (res.status === 401) {
      window.location.replace("/login");
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const promptText = data.prompt || "";
    if (!promptText) throw new Error("Empty prompt");
    const copied = await copyTextToClipboard(promptText);
    if (copied) {
      btn.textContent = "Đã chép ✓";
      showToast("Đã chép prompt thị trường & lệnh đang mở cho Gemini vào clipboard.");
      setTimeout(() => {
        btn.textContent = origLabel;
        btn.disabled = false;
      }, 2200);
    } else {
      btn.textContent = origLabel;
      btn.disabled = false;
      if ($("prompt-preview-text") && $("prompt-modal")) {
        $("prompt-preview-text").value = promptText;
        $("prompt-modal").showModal();
        $("prompt-preview-text").focus();
        $("prompt-preview-text").select();
      }
      showToast("Trình duyệt chặn tự động chép — hãy nhấn Ctrl+C trong hộp thoại.");
    }
  } catch (_) {
    btn.textContent = origLabel;
    btn.disabled = false;
    showToast("Không tải được prompt Gemini.");
  }
});

if ($("btn-close-prompt-modal")) {
  $("btn-close-prompt-modal").addEventListener("click", () => $("prompt-modal").close());
}
if ($("btn-cancel-prompt-modal")) {
  $("btn-cancel-prompt-modal").addEventListener("click", () => $("prompt-modal").close());
}
if ($("btn-modal-copy-prompt")) {
  $("btn-modal-copy-prompt").addEventListener("click", async () => {
    const ta = $("prompt-preview-text");
    if (!ta) return;
    ta.focus();
    ta.select();
    const ok = await copyTextToClipboard(ta.value);
    showToast(ok ? "Đã chép prompt vào clipboard." : "Hãy nhấn Ctrl+C để chép.");
    if (ok) $("prompt-modal").close();
  });
}

$("btn-open-add").addEventListener("click", () => openAddOrderModal(null));
$("btn-open-add-2").addEventListener("click", () => openAddOrderModal(null));

async function saveAutoSetting(patch) {
  const res = await fetch("/api/settings", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  if (res.ok) {
    showToast("Đã lưu cài đặt tự động giao dịch.");
    await loadSnapshot();
  }
}

$("chk-auto-execute").addEventListener("change", (ev) => {
  saveAutoSetting({ auto_execute: ev.target.checked });
});

$("chk-auto-soft-sl").addEventListener("change", (ev) => {
  saveAutoSetting({ auto_soft_sl: ev.target.checked });
});

$("chk-auto-trail").addEventListener("change", (ev) => {
  saveAutoSetting({ auto_trail_pending: ev.target.checked });
});

if ($("chk-auto-five-strategies")) {
  $("chk-auto-five-strategies").addEventListener("change", (ev) => {
    saveAutoSetting({ auto_five_strategies: ev.target.checked });
  });
}

if ($("chk-auto-signal")) {
  $("chk-auto-signal").addEventListener("change", (ev) => {
    saveAutoSetting({ auto_signal_bot: ev.target.checked });
  });
}

if ($("chk-auto-short")) {
  $("chk-auto-short").addEventListener("change", (ev) => {
    saveAutoSetting({ auto_short_bot: ev.target.checked });
  });
}
$("btn-close-modal").addEventListener("click", () => $("order-modal").close());
$("btn-cancel-modal").addEventListener("click", () => $("order-modal").close());
$("order-form").addEventListener("submit", saveOrderForm);

if ($("btn-push-sheet")) {
  $("btn-push-sheet").addEventListener("click", async () => {
    const btn = $("btn-push-sheet");
    btn.disabled = true;
    try {
      const res = await fetch("/api/orders/sync-sheet-push", { method: "POST" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast(data.detail || "Không đẩy được lên Google Sheet.");
        return;
      }
      showToast(`Đã đẩy ${data.synced_orders || 0} lệnh & bảng 5 phương thức lên Google Sheet.`);
      await loadSnapshot();
    } finally {
      btn.disabled = false;
    }
  });
}

if ($("btn-sync-sheet")) {
  $("btn-sync-sheet").addEventListener("click", async () => {
    const btn = $("btn-sync-sheet");
    btn.disabled = true;
    try {
      const res = await fetch("/api/orders/sync-sheet", { method: "POST" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast(data.detail || "Không đồng bộ được với Google Sheet.");
        return;
      }
      showToast(`Đồng bộ 2 chiều xong: nạp ${data.imported || 0} lệnh, lưu ${data.pushed_orders || 0} lệnh lên Google Sheet.`);
      await loadSnapshot();
    } finally {
      btn.disabled = false;
    }
  });
}

$("btn-tg-test").addEventListener("click", async () => {
  const res = await fetch("/api/telegram/test", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
  const data = await res.json().catch(() => ({}));
  showToast(res.ok ? data.message : data.detail || "Chưa cấu hình Telegram.");
});

$("btn-tg-summary").addEventListener("click", async () => {
  const res = await fetch("/api/telegram/send-summary", { method: "POST" });
  const data = await res.json().catch(() => ({}));
  showToast(res.ok ? data.message : data.detail || "Chưa cấu hình Telegram.");
});

if ($("btn-tg-ai")) {
  $("btn-tg-ai").addEventListener("click", async () => {
    const btn = $("btn-tg-ai");
    btn.disabled = true;
    btn.textContent = "Đang gọi AI...";
    try {
      const res = await fetch("/api/ai/send-telegram", { method: "POST" });
      const data = await res.json().catch(() => ({}));
      showToast(res.ok ? data.message || "Đã gửi bản tin AI sang Telegram." : data.detail || "Lỗi gửi bản tin AI.");
    } finally {
      btn.disabled = false;
      btn.textContent = "✦ Gửi AI ngay";
    }
  });
}

window.addEventListener("resize", () => {
  if (state.assetDetail && state.assetDetail.timeframes?.[state.selectedTf]) {
    drawCandlestickAndRsi(state.assetDetail.timeframes[state.selectedTf], state.assetDetail.symbol);
  }
});

async function checkAuthStatus() {
  try {
    const res = await fetch("/api/auth/status");
    if (!res.ok) return;
    const data = await res.json();
    state.authEnabled = Boolean(data.enabled);
    state.authUsername = data.username || null;
    state.authRole = data.role || "admin";
    state.authIsPrimary = Boolean(data.is_primary);
    if (state.authEnabled && !data.authenticated) {
      window.location.replace("/login");
      return;
    }
    const authBox = $("auth-actions");
    if (authBox) {
      authBox.hidden = !state.authEnabled;
    }
    const isAdmin = !state.authEnabled || state.authRole === "admin";
    if ($("btn-manage-users")) {
      $("btn-manage-users").hidden = !(state.authEnabled && isAdmin);
      const pendingCnt = Number(data.pending_count || 0);
      $("btn-manage-users").textContent = pendingCnt > 0 ? `+ Tài khoản (${pendingCnt} chờ duyệt)` : "+ Tạo tài khoản";
      $("btn-manage-users").classList.toggle("btn-pending-alert", pendingCnt > 0);
    }
    if ($("auth-role-badge")) {
      $("auth-role-badge").hidden = !(state.authEnabled && !isAdmin);
      if (!isAdmin && state.authUsername) {
        $("auth-role-badge").textContent = `${state.authUsername} · Chỉ xem`;
      }
    }
    applyRolePermissions(isAdmin);
    if ($("p-username") && state.authUsername) {
      $("p-username").value = state.authUsername;
      $("p-username").readOnly = state.authEnabled && !state.authIsPrimary;
    }
  } catch (_) {}
}

function applyRolePermissions(isAdmin) {
  ["btn-open-add", "btn-open-add-2", "btn-quick-order", "btn-refresh", "btn-tg-test", "btn-tg-summary", "btn-tg-ai", "btn-ai-send-tg"].forEach((id) => {
    const el = $(id);
    if (!el) return;
    if (!isAdmin) {
      el.disabled = true;
      el.title = "Tài khoản Chỉ xem không có quyền chỉnh sửa";
    }
  });
  ["chk-auto-execute", "chk-auto-soft-sl", "chk-auto-trail", "chk-auto-five-strategies", "chk-auto-signal", "chk-auto-short"].forEach((id) => {
    const el = $(id);
    if (el && !isAdmin) el.disabled = true;
  });
}

/* Admin User Management Modal */
let lastCreatedCredText = "";

function generateRandomPassword(len = 10) {
  const chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789@#";
  let out = "";
  const buf = new Uint32Array(len);
  if (window.crypto && window.crypto.getRandomValues) {
    window.crypto.getRandomValues(buf);
    for (let i = 0; i < len; i++) out += chars[buf[i] % chars.length];
  } else {
    for (let i = 0; i < len; i++) out += chars[Math.floor(Math.random() * chars.length)];
  }
  return out;
}

function renderUsersTable(users) {
  const tb = $("users-tbody");
  if (!tb) return;
  const pendingCnt = (users || []).filter((u) => u.status === "pending").length;
  if ($("btn-manage-users") && !$("btn-manage-users").hidden) {
    $("btn-manage-users").textContent = pendingCnt > 0 ? `+ Tài khoản (${pendingCnt} chờ duyệt)` : "+ Tạo tài khoản";
    $("btn-manage-users").classList.toggle("btn-pending-alert", pendingCnt > 0);
  }
  if (!users || !users.length) {
    tb.innerHTML = '<tr><td colspan="6" class="empty-cell">Chưa có tài khoản nào.</td></tr>';
    return;
  }
  tb.innerHTML = users
    .map((u) => {
      const isPending = u.status === "pending";
      const roleBadge = u.is_primary
        ? '<span class="badge badge-bull">Admin chính</span>'
        : isPending
        ? '<span class="badge badge-warn">Chờ duyệt</span>'
        : u.role === "admin"
        ? '<span class="badge badge-bull">Quản trị</span>'
        : '<span class="badge badge-neutral">Chỉ xem</span>';
      const statusBadge = isPending
        ? '<span class="badge badge-warn">Chờ phê duyệt</span>'
        : u.active
        ? '<span class="badge badge-bull">Hoạt động</span>'
        : '<span class="badge badge-bear">Đã khóa</span>';
      const tgCell = u.telegram_chat_id
        ? `<span class="mono" style="font-size:11.5px;">${escapeHtml(u.telegram_chat_id)}</span> ${
            u.telegram_enabled ? '<span class="badge badge-bull">Bật</span>' : '<span class="badge badge-neutral">Tắt</span>'
          }`
        : '<span class="muted-hint">Chưa gắn</span>';
      const uEsc = escapeHtml(u.username);
      let actions = '<span class="muted-hint">Bảo vệ</span>';
      if (!u.is_primary && isPending) {
        actions = `<div class="user-actions">
            <button type="button" class="btn btn-primary btn-xs" data-uact="approve" data-user="${uEsc}" data-role="viewer">✓ Duyệt (Xem)</button>
            <button type="button" class="btn btn-ai btn-xs" data-uact="approve" data-user="${uEsc}" data-role="admin">✓ Duyệt (Admin)</button>
            <button type="button" class="btn btn-danger btn-xs" data-uact="reject" data-user="${uEsc}">✕ Từ chối</button>
          </div>`;
      } else if (!u.is_primary) {
        const tgBtn = u.telegram_chat_id
          ? `<button type="button" class="btn btn-secondary btn-xs" data-uact="tgtoggle" data-user="${uEsc}" data-tgen="${u.telegram_enabled ? "0" : "1"}">${u.telegram_enabled ? "Tắt TG" : "Bật TG"}</button>`
          : "";
        actions = `<div class="user-actions">
            ${tgBtn}
            <button type="button" class="btn btn-secondary btn-xs" data-uact="settg" data-user="${uEsc}" data-tgid="${escapeHtml(u.telegram_chat_id || "")}">${u.telegram_chat_id ? "Sửa TG" : "Gắn TG"}</button>
            <button type="button" class="btn btn-secondary btn-xs" data-uact="role" data-user="${uEsc}" data-role="${u.role === "admin" ? "viewer" : "admin"}">${u.role === "admin" ? "Hạ Xem" : "Lên Admin"}</button>
            <button type="button" class="btn btn-secondary btn-xs" data-uact="toggle" data-user="${uEsc}" data-active="${u.active ? "0" : "1"}">${u.active ? "Khóa" : "Mở khóa"}</button>
            <button type="button" class="btn btn-secondary btn-xs" data-uact="resetpwd" data-user="${uEsc}">Đặt MK</button>
            <button type="button" class="btn btn-danger btn-xs" data-uact="delete" data-user="${uEsc}">Xóa</button>
          </div>`;
      }
      return `<tr class="${isPending ? "row-pending" : ""}">
        <td><strong>${uEsc}</strong></td>
        <td>${roleBadge}</td>
        <td>${tgCell}</td>
        <td>${escapeHtml(u.note || "—")}</td>
        <td>${statusBadge}</td>
        <td class="num">${actions}</td>
      </tr>`;
    })
    .join("");
}

async function loadUsersList() {
  const tb = $("users-tbody");
  if (tb) tb.innerHTML = '<tr><td colspan="6" class="empty-cell">Đang tải danh sách tài khoản...</td></tr>';
  try {
    const res = await fetch("/api/auth/users");
    if (res.status === 401) {
      window.location.replace("/login");
      return;
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(data.detail || "Không tải được danh sách tài khoản.");
      return;
    }
    renderUsersTable(data.users || []);
  } catch (_) {
    showToast("Lỗi kết nối khi tải danh sách tài khoản.");
  }
}

if ($("btn-manage-users")) {
  $("btn-manage-users").addEventListener("click", () => {
    const form = $("create-user-form");
    if (form) form.reset();
    if ($("user-created-banner")) $("user-created-banner").hidden = true;
    $("users-modal").showModal();
    loadUsersList();
  });
}
if ($("btn-close-users-modal")) {
  $("btn-close-users-modal").addEventListener("click", () => $("users-modal").close());
}
if ($("btn-cancel-users-modal")) {
  $("btn-cancel-users-modal").addEventListener("click", () => $("users-modal").close());
}
if ($("btn-gen-pwd")) {
  $("btn-gen-pwd").addEventListener("click", () => {
    if ($("u-password")) $("u-password").value = generateRandomPassword(10);
  });
}
if ($("btn-copy-user-cred")) {
  $("btn-copy-user-cred").addEventListener("click", async () => {
    if (!lastCreatedCredText) return;
    const ok = await copyTextToClipboard(lastCreatedCredText);
    showToast(ok ? "Đã chép link + tài khoản + mật khẩu để gửi khách." : "Không tự động chép được.");
  });
}
if ($("create-user-form")) {
  $("create-user-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const username = ($("u-username").value || "").trim();
    const password = $("u-password").value || "";
    const role = $("u-role").value || "viewer";
    const note = ($("u-note").value || "").trim();
    const telegram_chat_id = ($("u-tg-id") ? $("u-tg-id").value : "").trim();
    const btn = $("btn-submit-create-user");
    if (btn) btn.disabled = true;
    try {
      const res = await fetch("/api/auth/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password, role, note, telegram_chat_id }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast(data.detail || "Không tạo được tài khoản.");
        return;
      }
      const roleTxt = role === "admin" ? "Quản trị (Admin)" : "Chỉ xem (Viewer)";
      lastCreatedCredText = `Trading Desk 24/7: ${window.location.origin}/\nTài khoản: ${username}\nMật khẩu: ${password}\nQuyền: ${roleTxt}`;
      if ($("user-created-text") && $("user-created-banner")) {
        $("user-created-text").textContent = `Đã tạo '${username}' (${roleTxt}) · Mật khẩu: ${password}`;
        $("user-created-banner").hidden = false;
      }
      renderUsersTable(data.users || []);
      $("create-user-form").reset();
      showToast(`Đã tạo tài khoản '${username}' thành công.`);
    } finally {
      if (btn) btn.disabled = false;
    }
  });
}
if ($("users-tbody")) {
  $("users-tbody").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[data-uact]");
    if (!btn) return;
    const act = btn.dataset.uact;
    const uname = btn.dataset.user;
    if (!uname) return;
    if (act === "approve") {
      const role = btn.dataset.role || "viewer";
      const res = await fetch(`/api/auth/users/${encodeURIComponent(uname)}/approve`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ role }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast(data.detail || "Không duyệt được tài khoản.");
        return;
      }
      renderUsersTable(data.users || []);
      showToast(data.message || `Đã duyệt tài khoản '${uname}'.`);
      return;
    }
    if (act === "reject") {
      if (!window.confirm(`Từ chối và xóa yêu cầu đăng ký '${uname}'?`)) return;
      const res = await fetch(`/api/auth/users/${encodeURIComponent(uname)}/reject`, { method: "POST" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast(data.detail || "Không từ chối được yêu cầu.");
        return;
      }
      renderUsersTable(data.users || []);
      showToast(data.message || `Đã từ chối '${uname}'.`);
      return;
    }
    if (act === "delete") {
      if (!window.confirm(`Xác nhận xóa vĩnh viễn tài khoản '${uname}'? Người này sẽ bị đăng xuất ngay lập tức.`)) return;
      const res = await fetch(`/api/auth/users/${encodeURIComponent(uname)}`, { method: "DELETE" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast(data.detail || "Không xóa được tài khoản.");
        return;
      }
      renderUsersTable(data.users || []);
      showToast(data.message || `Đã xóa tài khoản '${uname}'.`);
      return;
    }
    let body = null;
    if (act === "role") {
      body = { role: btn.dataset.role };
    } else if (act === "toggle") {
      body = { active: btn.dataset.active === "1" };
    } else if (act === "tgtoggle") {
      body = { telegram_enabled: btn.dataset.tgen === "1" };
    } else if (act === "settg") {
      const cur = btn.dataset.tgid || "";
      const nextTg = window.prompt(
        `Nhập Telegram Chat ID cho '${uname}' (để trống nếu muốn gỡ Telegram):`,
        cur
      );
      if (nextTg === null) return;
      body = { telegram_chat_id: nextTg.trim(), telegram_enabled: Boolean(nextTg.trim()) };
    } else if (act === "resetpwd") {
      const suggested = generateRandomPassword(10);
      const newPwd = window.prompt(`Nhập mật khẩu mới cho '${uname}' (tối thiểu 6 ký tự):`, suggested);
      if (!newPwd) return;
      if (newPwd.length < 6) {
        showToast("Mật khẩu mới phải có ít nhất 6 ký tự.");
        return;
      }
      body = { password: newPwd };
    }
    if (!body) return;
    const res = await fetch(`/api/auth/users/${encodeURIComponent(uname)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(data.detail || "Không cập nhật được tài khoản.");
      return;
    }
    renderUsersTable(data.users || []);
    if (act === "resetpwd" && body.password) {
      lastCreatedCredText = `Trading Desk 24/7: ${window.location.origin}/\nTài khoản: ${uname}\nMật khẩu mới: ${body.password}`;
      if ($("user-created-text") && $("user-created-banner")) {
        $("user-created-text").textContent = `Đã đặt lại mật khẩu cho '${uname}': ${body.password}`;
        $("user-created-banner").hidden = false;
      }
    }
    showToast(`Đã cập nhật tài khoản '${uname}'.`);
  });
}

if ($("btn-logout")) {
  $("btn-logout").addEventListener("click", async () => {
    try {
      await fetch("/api/auth/logout", { method: "POST" });
    } finally {
      window.location.replace("/login");
    }
  });
}

if ($("btn-change-pwd")) {
  $("btn-change-pwd").addEventListener("click", () => {
    const form = $("password-form");
    if (form) form.reset();
    if ($("p-username") && state.authUsername) {
      $("p-username").value = state.authUsername;
    }
    $("password-modal").showModal();
  });
}

if ($("btn-close-pwd-modal")) {
  $("btn-close-pwd-modal").addEventListener("click", () => $("password-modal").close());
}

if ($("btn-cancel-pwd-modal")) {
  $("btn-cancel-pwd-modal").addEventListener("click", () => $("password-modal").close());
}

if ($("password-form")) {
  $("password-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const newPwd = $("p-new").value;
    const confirmPwd = $("p-confirm").value;
    if (newPwd !== confirmPwd) {
      showToast("Mật khẩu nhập lại không khớp.");
      return;
    }
    const res = await fetch("/api/auth/change-password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        new_username: $("p-username").value.trim(),
        current_password: $("p-current").value,
        new_password: newPwd,
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(data.detail || "Không đổi được mật khẩu.");
      return;
    }
    state.authUsername = data.username || state.authUsername;
    $("password-modal").close();
    showToast("Đã cập nhật mật khẩu đăng nhập thành công.");
  });
}

// Boot
checkAuthStatus();
loadSnapshot();
connectBinanceWS();
connectBinanceFuturesWS();
connectSSE();
