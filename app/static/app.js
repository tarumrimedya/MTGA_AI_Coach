const state = {
  matches: [],
  decks: [],
  families: [],
  selectedId: null,
  selectedDeckFamily: null,
  selectedRecDeck: null,
  recFamilyVersions: [],
  overviewCtx: { family: null, crossTarget: null, concreteDeck: null },
  chatAbort: { coaching: null, deckbuilder: null },
  chatBusy: { coaching: false, deckbuilder: false },
  chatDrafts: new Map(),
  chatLoadToken: 0,
  trendMode: "wr",
  trendResultFilter: null,
  trendCustomFilter: null,
  lastOverviewArgs: null,
  currentMatch: null,
  latestInsight: null,
  hasApiKey: false,
  model: "gemini-4-hydrogen",
  matchModel: "gemini-3.5-flash-lite",
  strategyModel: "gemini-4-hydrogen",
  minMatchesForRec: 5,
  expandedDecks: new Set(),
  versionFilterByFamily: {},
  dateFilterByFamily: {},
  activeCardNames: new Set(),
  turnSceneCache: new Map(),
  activeReportJob: null,
  _reportPollTimer: null,
  _lastReportDoneSteps: -1,
  _lastReportStatus: null,
  _ecoMatchesOverride: null,
};

const $ = (id) => document.getElementById(id);

function getAppToken() {
  return document.querySelector('meta[name="app-token"]')?.getAttribute("content") || "";
}

async function copyTextSafe(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      ta.remove();
      return ok;
    } catch {
      return false;
    }
  }
}

async function pasteIntoInput(el) {
  try {
    const txt = await navigator.clipboard.readText();
    if (txt) {
      el.value = txt.trim();
      el.dispatchEvent(new Event("input", { bubbles: true }));
      showToast("Panodan yapıştırıldı.");
    }
  } catch {
    el.focus();
    showToast("Ctrl+V ile yapıştırabilirsin.");
  }
}

function showToast(msg, ms = 3200) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), ms);
}

async function refreshAppToken() {
  try {
    const res = await fetch("/", { cache: "no-store" });
    if (!res.ok) return false;
    const html = await res.text();
    const m = html.match(/<meta\s+name="app-token"\s+content="([^"]+)"/i);
    if (!m) return false;
    let meta = document.querySelector('meta[name="app-token"]');
    if (!meta) {
      meta = document.createElement("meta");
      meta.setAttribute("name", "app-token");
      document.head.appendChild(meta);
    }
    meta.setAttribute("content", m[1]);
    return true;
  } catch {
    return false;
  }
}

async function api(url, opts = {}, _retriedToken = false) {
  const headers = { "Content-Type": "application/json", "X-App-Token": getAppToken(), ...(opts.headers || {}) };
  const res = await fetch(url, {
    ...opts,
    headers,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const msg = data.detail || data.error || `HTTP ${res.status}`;
    if (res.status === 403 && !_retriedToken && String(msg).toLowerCase().includes("oturum belirteci")) {
      const ok = await refreshAppToken();
      if (ok) return api(url, opts, true);
    }
    throw new Error(msg);
  }
  return data;
}

function fmtDate(iso) {
  if (!iso) return "-";
  return iso.replace("T", " ").slice(0, 16);
}

function fmtDuration(sec) {
  if (!sec) return "0:00";
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function manaBadgeHtml(status) {
  if (status === "flood") return '<span class="badge badge-warn">Mana Flood</span>';
  if (status === "screw") return '<span class="badge badge-warn">Mana Screw</span>';
  return '<span class="badge badge-neutral">Dengeli Mana</span>';
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function cardImgUrl(name) {
  return `/api/card-image?name=${encodeURIComponent(name || "")}`;
}

function cardArtUrl(name, grpId = null) {
  const base = `/api/card-image?name=${encodeURIComponent(name || "")}&variant=art_crop`;
  return grpId ? `${base}&grp_id=${encodeURIComponent(grpId)}` : base;
}

// --- Kart adi vurgulama + otomatik popup ([data-card-preview]) ---
const _CARD_ALIAS_STOPWORDS = new Set([
  "the", "mana", "land", "card", "turn", "life", "deck", "aura", "token",
  "damage", "attack", "block", "swamp", "plains", "island", "mountain", "forest",
  "spell", "hand", "play", "cast", "draw", "exile", "destroy", "target", "counter",
  "origin", "shadow", "dark", "light", "white", "black", "blue", "green", "red",
]);
let _cardLinkCache = { sig: "", regex: null, map: new Map() };

function registerCardNames(names, replace = false) {
  if (replace) state.activeCardNames = new Set();
  for (const raw of names || []) {
    if (typeof raw !== "string") continue;
    const n = raw.trim();
    if (n.length < 3) continue;
    const low = n.toLowerCase();
    if (low === "gizli kart" || low === "bilinmeyen kart" || low === "unknown") continue;
    state.activeCardNames.add(n);
  }
}

function _getCardLinkMatcher(extraNames = []) {
  const merged = new Set(state.activeCardNames);
  for (const raw of extraNames || []) {
    if (typeof raw === "string" && raw.trim().length >= 3) merged.add(raw.trim());
  }
  if (!merged.size) return null;
  const sortedCanonical = Array.from(merged).sort();
  const sig = sortedCanonical.join("\u0001");
  if (sig === _cardLinkCache.sig && _cardLinkCache.regex) return _cardLinkCache;

  const aliasMap = new Map();
  // 1) Tam kart adlari (en yuksek oncelik)
  for (const canonical of sortedCanonical) {
    const key = escapeHtml(canonical).toLowerCase();
    if (key.length >= 3) aliasMap.set(key, canonical);
    if (canonical.includes("//")) {
      const front = canonical.split("//")[0].trim();
      if (front.length >= 3) {
        const fk = escapeHtml(front).toLowerCase();
        if (!aliasMap.has(fk)) aliasMap.set(fk, canonical);
      }
    }
  }
  // 2) Efsanevi kart kisa adlari (virgulden onceki kisim, orn: Cecil -> Cecil, Dark Knight)
  for (const canonical of sortedCanonical) {
    if (!canonical.includes(",")) continue;
    const prefix = canonical.split(",")[0].trim();
    const pLow = prefix.toLowerCase();
    if (prefix.length < 4 || _CARD_ALIAS_STOPWORDS.has(pLow)) continue;
    if (prefix.split(/\s+/).length > 2) continue;
    const pk = escapeHtml(prefix).toLowerCase();
    if (!aliasMap.has(pk)) aliasMap.set(pk, canonical);
  }

  const keys = Array.from(aliasMap.keys())
    .sort((a, b) => b.length - a.length)
    .map((k) => k.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  if (!keys.length) return null;

  let regex = null;
  try {
    regex = new RegExp(`(?<![A-Za-z0-9\\u00C0-\\u024F])(${keys.join("|")})(?![A-Za-z0-9\\u00C0-\\u024F])`, "gi");
  } catch {
    regex = new RegExp(`\\b(${keys.join("|")})\\b`, "gi");
  }
  _cardLinkCache = { sig, regex, map: aliasMap };
  return _cardLinkCache;
}

function linkifyCardNames(htmlStr, extraNames = []) {
  if (!htmlStr) return "";
  const matcher = _getCardLinkMatcher(extraNames);
  if (!matcher) return htmlStr;

  const parts = String(htmlStr).split(/(<[^>]+>)/g);
  let codeDepth = 0;
  let refDepth = 0;

  return parts
    .map((part) => {
      if (!part) return "";
      if (part.startsWith("<")) {
        const lower = part.toLowerCase();
        if (lower.startsWith("<code")) codeDepth += 1;
        else if (lower.startsWith("</code")) codeDepth = Math.max(0, codeDepth - 1);
        else if (lower.startsWith("<span") && lower.includes("card-ref")) refDepth += 1;
        else if (lower.startsWith("</span") && refDepth > 0) refDepth -= 1;
        return part;
      }
      if (codeDepth > 0 || refDepth > 0) return part;
      return part.replace(matcher.regex, (matched) => {
        const canonical = matcher.map.get(matched.toLowerCase());
        if (!canonical) return matched;
        return `<span class="card-ref" data-card-preview="${escapeHtml(canonical)}">${matched}</span>`;
      });
    })
    .join("");
}

function richText(raw, extraNames = []) {
  return linkifyCardNames(escapeHtml(raw || ""), extraNames);
}

// --- Gorsel Tur / Savas Sahnesi (Recurring Patterns & Critical Moments) ---
function extractTurnRefs(text) {
  if (!text) return [];
  const refs = [];
  const seen = new Set();
  const push = (mStr, tStr) => {
    const matchId = Number(mStr);
    const turn = Number(tStr);
    if (!Number.isInteger(matchId) || !Number.isInteger(turn) || matchId <= 0 || turn <= 0) return;
    const key = `${matchId}:${turn}`;
    if (seen.has(key)) return;
    seen.add(key);
    refs.push({ matchId, turn });
  };
  const s = String(text);
  const re1 = /\(?#(\d+)\)?[^#]{0,52}?(?:Tur\s*(\d+)|(\d+)\.\s*tur)/gi;
  let m;
  while ((m = re1.exec(s)) !== null) {
    push(m[1], m[2] || m[3]);
  }
  const re2 = /\b(?:Tur\s*(\d+)|(\d+)\.\s*tur)[^#\d]{0,16}\(?#(\d+)\)?/gi;
  while ((m = re2.exec(s)) !== null) {
    push(m[3], m[1] || m[2]);
  }
  return refs.slice(0, 3);
}

async function fetchTurnScene(matchId, turn) {
  const key = `${matchId}:${turn}`;
  if (state.turnSceneCache.has(key)) return state.turnSceneCache.get(key);
  try {
    const data = await api(`/api/matches/${matchId}/turn-scene?turn=${turn}`);
    state.turnSceneCache.set(key, data);
    return data;
  } catch {
    return null;
  }
}

function renderSceneCardChipHtml(name, owner, opts = {}) {
  const ownerCls = owner === "SEN" ? "owner-me" : owner === "RAKIP" ? "owner-opp" : "";
  const deadCls = opts.died ? "is-dead" : "";
  const ownerLbl = owner === "SEN" ? "SEN" : owner === "RAKIP" ? "RAKİP" : "";
  const qtyPrefix = opts.qty && opts.qty > 1 ? `${opts.qty}x ` : "";
  const subParts = [];
  if (ownerLbl) subParts.push(ownerLbl);
  if (opts.stats) subParts.push(opts.stats);
  if (opts.pumped) subParts.push("⚡+buff");
  if (opts.died) subParts.push("💀 Öldü");
  return `
    <div class="scene-card-chip ${ownerCls} ${deadCls}" data-card-preview="${escapeHtml(name)}" title="${escapeHtml(name)}">
      <div class="scene-card-thumb-wrap is-loading">
        <img class="scene-card-thumb" src="${cardArtUrl(name)}" alt="${escapeHtml(name)}" loading="lazy" />
        ${opts.died ? '<span class="scene-dead-mark" aria-hidden="true">💀</span>' : ""}
      </div>
      <div class="scene-card-meta">
        <span class="scene-card-name">${escapeHtml(qtyPrefix + name)}</span>
        ${subParts.length ? `<span class="scene-card-sub">${escapeHtml(subParts.join(" • "))}</span>` : ""}
      </div>
    </div>
  `;
}

function _formatLifeDelta(delta) {
  if (!delta) return "";
  const cls = delta < 0 ? "scene-delta-neg" : "scene-delta-pos";
  const sign = delta > 0 ? "+" : "";
  return ` <span class="${cls}">(${sign}${delta})</span>`;
}

function renderTurnSceneHtml(sc) {
  if (!sc) return "";
  const hasContent =
    (sc.combat && sc.combat.length) ||
    (sc.plays && sc.plays.length) ||
    (sc.deaths && sc.deaths.length);
  if (!hasContent) return "";

  const activeCls = sc.active_player === "SEN" ? "me" : "opp";
  const activeLbl = sc.active_player === "SEN" ? "SEN" : sc.active_player === "RAKIP" ? "RAKİP" : "-";
  const winBadge =
    sc.winner === "SEN"
      ? '<span class="badge badge-win">G</span>'
      : sc.winner === "RAKIP"
      ? '<span class="badge badge-loss">M</span>'
      : "";
  const dateLbl = sc.start_time ? fmtDate(sc.start_time).slice(5, 16) : "";

  const combatHtml = (sc.combat || [])
    .map((c) => {
      const atkChip = renderSceneCardChipHtml(c.attacker, c.player, {
        stats: c.stats,
        qty: c.qty,
        died: c.died,
        pumped: c.pumped,
      });
      if (c.blockers && c.blockers.length) {
        const outDmg = c.damage_to_blockers || "";
        const inDmg = c.damage_taken || "";
        const vsLbl = outDmg || inDmg ? `⚔ ${outDmg || 0} ⇄ ${inDmg || 0} 🛡` : "⚔ Blok 🛡";
        const blkHtml = c.blockers
          .map((b) =>
            renderSceneCardChipHtml(b.blocker, b.player, {
              died: b.died,
              pumped: b.pumped,
            })
          )
          .join("");
        return `
          <div class="scene-clash">
            ${atkChip}
            <span class="scene-vs combat">${vsLbl}</span>
            <div class="scene-blockers-wrap">${blkHtml}</div>
          </div>`;
      }
      const isTargetMe = c.target === "SEN";
      const tgtText =
        c.damage_to_target > 0
          ? `💥 -${c.damage_to_target} ${isTargetMe ? "SEN" : c.target === "RAKIP" ? "RAKİP" : c.target}`
          : `→ ${isTargetMe ? "SEN" : c.target === "RAKIP" ? "RAKİP" : c.target}`;
      return `
        <div class="scene-clash">
          ${atkChip}
          <span class="scene-vs ${c.damage_to_target > 0 ? "damage" : "combat"}">⚔ Saldırdı</span>
          <span class="scene-target-player ${isTargetMe ? "me" : ""}">${escapeHtml(tgtText)}</span>
        </div>`;
    })
    .join("");

  const playsHtml = (sc.plays || [])
    .map((p) => {
      const srcChip = renderSceneCardChipHtml(p.card, p.player);
      const actLbl = p.countered
        ? "🚫 İptal Edildi"
        : p.kind === "ability"
        ? "🔧 Yetenek"
        : "⚡ Büyü";
      const targets = p.targets || [];
      let tgtHtml = "";
      if (targets.length) {
        const oppOwner = p.player === "SEN" ? "RAKIP" : p.player === "RAKIP" ? "SEN" : "";
        const killedSet = new Set(p.killed_targets || []);
        const items = targets
          .map((t) => {
            if (t === "SEN" || t === "RAKIP") {
              return `<span class="scene-target-player ${t === "SEN" ? "me" : ""}">${t === "SEN" ? "SEN" : "RAKİP"}</span>`;
            }
            const tOwner = killedSet.has(t) ? oppOwner : "";
            return renderSceneCardChipHtml(t, tOwner, { died: killedSet.has(t) });
          })
          .join("");
        tgtHtml = `<span class="scene-vs spell">${actLbl} →</span><div class="scene-blockers-wrap">${items}</div>`;
      } else {
        tgtHtml = `<span class="scene-vs spell">${actLbl}</span>`;
      }
      return `<div class="scene-spell-row">${srcChip}${tgtHtml}</div>`;
    })
    .join("");

  const deathsHtml =
    sc.deaths && sc.deaths.length
      ? `<div class="scene-death-row">
           <span class="scene-vs damage">💀 Sahadan Gitti</span>
           ${sc.deaths.map((d) => renderSceneCardChipHtml(d.card, d.player, { died: true })).join("")}
         </div>`
      : "";

  const handHtml =
    sc.hand_end && sc.hand_end.length
      ? `<div class="scene-hand-row">
           <span>✋ Tur sonu el:</span>
           ${sc.hand_end
             .map((c) => `<span class="scene-mini-pill" data-card-preview="${escapeHtml(c)}">${escapeHtml(c)}</span>`)
             .join("")}
         </div>`
      : "";

  return `
    <div class="scene-board">
      <div class="scene-header">
        <div class="scene-header-left">
          <span class="scene-turn-pill ${activeCls}">#${sc.match_id} • TUR ${sc.turn} (${activeLbl})</span>
          ${winBadge}
          ${dateLbl ? `<span class="muted">${escapeHtml(dateLbl)}</span>` : ""}
        </div>
        <div class="scene-header-right">
          <span class="scene-life-pill">SEN ${sc.life_me}${_formatLifeDelta(sc.life_delta_me)}</span>
          <span class="scene-life-pill">RAKİP ${sc.life_opp}${_formatLifeDelta(sc.life_delta_opp)}</span>
          <button type="button" class="btn btn-secondary btn-xs scene-jump-btn" data-jump-match="${sc.match_id}" data-jump-turn="${sc.turn}">📜 Tura Git →</button>
        </div>
      </div>
      <div class="scene-stage">
        ${combatHtml}
        ${playsHtml}
        ${deathsHtml}
      </div>
      ${handHtml}
    </div>
  `;
}

async function openMatchAtTurn(matchId, turn) {
  if (!state.currentMatch || state.currentMatch.id !== matchId) {
    await selectMatch(matchId);
  }
  document.querySelectorAll("#matchDetail .tab").forEach((b) => b.classList.remove("active"));
  document.querySelectorAll("#matchDetail .tab-content").forEach((c) => c.classList.remove("active"));
  document.querySelector('#matchDetail .tab[data-tab="timeline"]')?.classList.add("active");
  $("tab-timeline")?.classList.add("active");
  requestAnimationFrame(() => {
    const targetCard = $("timelineContainer")?.querySelector(`.turn-card[data-turn="${turn}"]`);
    if (!targetCard) return;
    targetCard.scrollIntoView({ behavior: "smooth", block: "center" });
    targetCard.classList.remove("highlight-pulse");
    void targetCard.offsetWidth;
    targetCard.classList.add("highlight-pulse");
  });
}

async function hydrateTurnScenes(rootEl) {
  if (!rootEl) return;
  const strips = Array.from(rootEl.querySelectorAll("[data-scene-refs]"));
  if (!strips.length) return;

  const jobs = strips.map(async (strip) => {
    let refs = [];
    try {
      refs = JSON.parse(strip.dataset.sceneRefs || "[]");
    } catch {
      return;
    }
    if (!refs.length) return;
    strip.innerHTML = `<div class="scene-loading">Tur sahnesi yükleniyor...</div>`;
    const scenes = await Promise.all(refs.map((r) => fetchTurnScene(r.matchId, r.turn)));
    if (!strip.isConnected) return;
    const html = scenes.map((sc) => renderTurnSceneHtml(sc)).filter(Boolean).join("");
    strip.innerHTML = html;
    strip.querySelectorAll(".scene-jump-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        openMatchAtTurn(Number(btn.dataset.jumpMatch), Number(btn.dataset.jumpTurn));
      });
    });
  });
  await Promise.all(jobs);
}

async function loadSummaryAndMatches() {
  const [summary, list] = await Promise.all([api("/api/summary"), api("/api/matches")]);
  state.matches = list.matches || [];
  state.decks = summary.stats?.decks || [];
  state.families = summary.stats?.families || [];
  state.latestInsight = summary.latest_insight;
  state.hasApiKey = summary.has_api_key;
  state.model = summary.model;
  state.matchModel = summary.match_model || summary.model;
  state.strategyModel = summary.strategy_model || summary.model;
  state.minMatchesForRec = summary.min_matches_for_rec ?? 5;

  const st = summary.stats;
  $("summaryPill").textContent = summary.syncing
    ? "Loglar taranıyor..."
    : `${st.total} maç • ${st.wins}G / ${st.losses}M (%${st.winrate}) • Flood: ${st.floods} / Screw: ${st.screws}`;
  $("matchCount").textContent = `${state.matches.length} maç`;
  if (summary.quota) renderQuotaWidget(summary.quota);
  if (summary.active_report_job) {
    renderReportJob(summary.active_report_job, { fromSummary: true });
    if (summary.active_report_job.status === "running") startReportPolling();
  }

  state.mtgaStatus = summary.mtga_status || {};
  if (summary.syncing) {
    state._syncPollCount = (state._syncPollCount || 0) + 1;
    if (state._syncPollCount <= 20) {
      clearTimeout(state._syncPollTimer);
      state._syncPollTimer = setTimeout(() => loadSummaryAndMatches().catch(() => {}), 1800);
    }
  } else {
    state._syncPollCount = 0;
    clearTimeout(state._syncPollTimer);
  }
  const banner = $("detailedLogsBanner");
  if (banner) {
    banner.classList.toggle("hidden", state.mtgaStatus.detailed_logs_enabled !== false);
  }
  if (
    !sessionStorage.getItem("mtga_setup_prompted") &&
    (!state.hasApiKey || state.mtgaStatus.detailed_logs_enabled === false || !state.mtgaStatus.game_dir_found)
  ) {
    sessionStorage.setItem("mtga_setup_prompted", "1");
    openSettingsModal("guide").catch(() => {});
  }

  const settingsBtn = $("settingsBtn");
  if (!state.hasApiKey || state.mtgaStatus.detailed_logs_enabled === false || !state.mtgaStatus.game_dir_found) {
    settingsBtn.classList.add("btn-warn");
    settingsBtn.textContent = "⚙ Kurulum Gerekli";
  } else {
    settingsBtn.classList.remove("btn-warn");
    settingsBtn.textContent = "⚙ Ayarlar";
  }

  renderMatchList();

  if (!state.selectedId && !state.selectedDeckFamily && state.matches.length > 0) {
    const firstMatch = state.matches[0];
    const fam = firstMatch.deck_family || firstMatch.deck_name || "Bilinmeyen Deste";
    const famMatches = state.matches.filter((m) => (m.deck_family || m.deck_name || "Bilinmeyen Deste") === fam);
    const vers = new Set(famMatches.map((m) => m.deck_name || "Bilinmeyen Deste"));
    const crossTarget = vers.size > 1 ? `family:${fam}` : `deck:${firstMatch.deck_name || fam}`;
    selectDeckOverview(fam, crossTarget, firstMatch.deck_name || fam);
  } else if (state.selectedId || state.selectedDeckFamily) {
    renderMatchList();
  }
}

function matchInDateFilter(match, filterKey) {
  if (!filterKey || filterKey === "all") return true;
  if (!match.start_time) return false;
  const mDate = new Date(match.start_time);
  if (Number.isNaN(mDate.getTime())) return true;
  const now = new Date();
  if (filterKey === "today") {
    return (
      mDate.getFullYear() === now.getFullYear() &&
      mDate.getMonth() === now.getMonth() &&
      mDate.getDate() === now.getDate()
    );
  }
  const days = filterKey === "7d" ? 7 : 30;
  return now.getTime() - mDate.getTime() <= days * 24 * 60 * 60 * 1000;
}

function renderMatchCard(m) {
  const isWin = m.winner === "SEN";
  const cls = [
    "match-item",
    isWin ? "win" : m.winner === "RAKIP" ? "loss" : "",
    m.id === state.selectedId ? "active" : "",
  ].join(" ");
  const resBadge = isWin
    ? '<span class="badge badge-win">GALİBİYET</span>'
    : m.winner === "RAKIP"
    ? '<span class="badge badge-loss">MAĞLUBİYET</span>'
    : '<span class="badge badge-neutral">DEVAM</span>';
  const manaStatus = m.stats?.mana_status;
  const manaTag =
    manaStatus === "flood"
      ? '<span class="badge badge-warn">Flood</span>'
      : manaStatus === "screw"
      ? '<span class="badge badge-warn">Screw</span>'
      : "";
  const aiTag = m.has_analysis ? '<span class="badge badge-gold">✦ Analizli</span>' : "";
  const verLabel = m.deck_version || "Orijinal";
  const isDerived = verLabel !== "Orijinal";
  return `
    <div class="${cls}" data-id="${m.id}">
      <div class="match-item-top">
        <span class="match-item-ver" title="${escapeHtml(m.deck_name || verLabel)}">
          <span class="match-ver-pill ${isDerived ? "derived" : ""}">${escapeHtml(verLabel)}</span>
          <span class="match-id-num">#${m.id}</span>
        </span>
        ${resBadge}
      </div>
      <div class="match-item-sub">
        <span>${fmtDate(m.start_time)}</span>
        <span>${m.turns} tur • Can ${m.final_life_me ?? "-"}:${m.final_life_opp ?? "-"}</span>
      </div>
      ${manaTag || aiTag ? `<div class="match-item-tags">${manaTag}${aiTag}</div>` : ""}
    </div>
  `;
}

function renderMatchList() {
  const container = $("matchList");
  if (!state.matches.length) {
    container.innerHTML =
      '<div class="empty-state muted" style="padding:16px">Henüz maç yok. MTG Arena\'da bir maç oyna veya "Logları Tara"ya bas.</div>';
    return;
  }

  const groups = new Map();
  for (const m of state.matches) {
    const fam = m.deck_family || m.deck_name || "Bilinmeyen Deste";
    if (!groups.has(fam)) groups.set(fam, []);
    groups.get(fam).push(m);
  }

  const famMetaMap = new Map((state.families || []).map((f) => [f.family, f]));

  container.innerHTML = Array.from(groups.entries())
    .map(([family, items]) => {
      const wins = items.filter((x) => x.winner === "SEN").length;
      const losses = items.filter((x) => x.winner === "RAKIP").length;
      const wr = items.length ? Math.round((wins / items.length) * 100) : 0;
      const isExpanded = state.expandedDecks.has(family);
      const collapsed = isExpanded ? "" : "collapsed";

      // Surum (iterasyon) kirilimi: Orijinal vs AI_0WC vs v2 vb.
      const versionMap = new Map();
      for (const it of items) {
        const dn = it.deck_name || "Bilinmeyen Deste";
        const ver = it.deck_version || "Orijinal";
        if (!versionMap.has(dn)) versionMap.set(dn, { name: dn, version: ver, items: [] });
        versionMap.get(dn).items.push(it);
      }
      const versions = Array.from(versionMap.values());
      const activeVer = state.versionFilterByFamily[family] || "__all__";
      const activeDate = state.dateFilterByFamily[family] || "all";

      const visibleItems = items.filter((x) => {
        if (activeVer !== "__all__" && (x.deck_name || "Bilinmeyen Deste") !== activeVer) return false;
        return matchInDateFilter(x, activeDate);
      });

      const origVer = versions.find((v) => v.version === "Orijinal");
      const origWr =
        origVer && origVer.items.length
          ? Math.round((origVer.items.filter((x) => x.winner === "SEN").length / origVer.items.length) * 100)
          : null;

      let versionBarHtml = "";
      if (versions.length > 1) {
        const pills = [
          `<button class="version-pill ${activeVer === "__all__" ? "active" : ""}" data-family="${escapeHtml(
            family
          )}" data-ver="__all__">Tümü (${items.length})</button>`,
        ];
        for (const v of versions) {
          const vw = v.items.filter((x) => x.winner === "SEN").length;
          const vl = v.items.filter((x) => x.winner === "RAKIP").length;
          const vwr = v.items.length ? Math.round((vw / v.items.length) * 100) : 0;
          let delta = "";
          if (origWr !== null && v.version !== "Orijinal") {
            const diff = vwr - origWr;
            if (diff > 0) delta = ` <span class="wr-up">↑+${diff}%</span>`;
            else if (diff < 0) delta = ` <span class="wr-down">↓${diff}%</span>`;
          }
          pills.push(
            `<button class="version-pill ${activeVer === v.name ? "active" : ""}" data-family="${escapeHtml(
              family
            )}" data-ver="${escapeHtml(v.name)}">${escapeHtml(v.version)}: ${vw}G/${vl}M (%${vwr})${delta}</button>`
          );
        }
        versionBarHtml = `<div class="version-bar">${pills.join("")}</div>`;
      }

      const dateOpts = [
        ["all", "Tümü"],
        ["today", "Bugün"],
        ["7d", "7 Gün"],
        ["30d", "30 Gün"],
      ];
      const dateBarHtml = `<div class="deck-date-bar">${dateOpts
        .map(
          ([k, lbl]) =>
            `<button class="version-pill date-pill ${activeDate === k ? "active" : ""}" data-family="${escapeHtml(
              family
            )}" data-date="${k}">${lbl}</button>`
        )
        .join("")}</div>`;

      const targetDeckForAdvisor = activeVer !== "__all__" ? activeVer : versions[0]?.name || family;
      const crossTarget =
        activeVer !== "__all__" ? `deck:${activeVer}` : versions.length > 1 ? `family:${family}` : `deck:${versions[0]?.name || family}`;

      const famMeta = famMetaMap.get(family) || {};
      const artSrc = famMeta.tile_card_name ? cardArtUrl(famMeta.tile_card_name, famMeta.tile_grp_id) : "";
      const wrCls = wr >= 50 ? "badge-win" : "badge-loss";
      const verBadge =
        versions.length > 1
          ? `<span class="mtga-role-pill">${versions.length} sürüm</span>`
          : `<span class="mtga-role-pill">1 sürüm</span>`;

      const isDeckSelected = state.selectedDeckFamily === family && !state.selectedId;
      return `
        <div class="deck-group ${collapsed} ${isDeckSelected ? "selected-deck" : ""}" data-deck="${escapeHtml(family)}" data-cross="${escapeHtml(crossTarget)}" data-concrete="${escapeHtml(targetDeckForAdvisor)}">
          <div class="deck-group-header">
            ${artSrc ? `<img class="sidebar-deck-art" src="${artSrc}" alt="${escapeHtml(famMeta.tile_card_name)}" loading="lazy" />` : ""}
            <div class="sidebar-deck-scrim">
              <div class="sidebar-deck-top">
                <div class="sidebar-deck-pills">
                  ${verBadge}
                  <span class="badge ${wrCls}">%${wr}</span>
                </div>
                <div class="deck-group-actions">
                  <span class="deck-group-caret" title="Maçları aç/kapat">▼</span>
                </div>
              </div>
              <div class="sidebar-deck-bottom">
                <div class="deck-group-name" title="${escapeHtml(family)}">${escapeHtml(family)}</div>
                <div class="deck-group-meta">${items.length} maç • ${wins}G / ${losses}M</div>
              </div>
            </div>
          </div>
          <div class="deck-group-body">
            ${versionBarHtml}
            ${dateBarHtml}
            ${
              visibleItems.length
                ? visibleItems.map(renderMatchCard).join("")
                : '<div class="muted" style="font-size:0.78rem;padding:6px">Bu tarih aralığında maç yok.</div>'
            }
          </div>
        </div>
      `;
    })
    .join("");

  container.querySelectorAll(".deck-group-caret").forEach((caret) => {
    caret.addEventListener("click", (e) => {
      e.stopPropagation();
      const groupEl = caret.closest(".deck-group");
      const dn = groupEl.dataset.deck;
      if (state.expandedDecks.has(dn)) {
        state.expandedDecks.delete(dn);
        groupEl.classList.add("collapsed");
      } else {
        state.expandedDecks.add(dn);
        groupEl.classList.remove("collapsed");
      }
    });
  });

  container.querySelectorAll(".deck-group-header").forEach((hdr) => {
    hdr.addEventListener("click", (e) => {
      if (e.target.closest(".deck-group-caret")) return;
      const groupEl = hdr.closest(".deck-group");
      const dn = groupEl.dataset.deck;
      if (state.expandedDecks.has(dn)) {
        state.expandedDecks.delete(dn);
      } else {
        state.expandedDecks.add(dn);
      }
      selectDeckOverview(dn, groupEl.dataset.cross, groupEl.dataset.concrete);
    });
  });

  container.querySelectorAll(".version-pill:not(.date-pill)").forEach((pill) => {
    pill.addEventListener("click", (e) => {
      e.stopPropagation();
      const fam = pill.dataset.family;
      state.versionFilterByFamily[fam] = pill.dataset.ver;
      renderMatchList();
      if (state.selectedDeckFamily === fam && !state.selectedId) {
        const groupEl = Array.from(container.querySelectorAll(".deck-group")).find(
          (g) => g.dataset.deck === fam
        );
        if (groupEl) {
          selectDeckOverview(groupEl.dataset.deck, groupEl.dataset.cross, groupEl.dataset.concrete);
        }
      }
    });
  });

  container.querySelectorAll(".date-pill").forEach((pill) => {
    pill.addEventListener("click", (e) => {
      e.stopPropagation();
      state.dateFilterByFamily[pill.dataset.family] = pill.dataset.date;
      renderMatchList();
    });
  });

  container.querySelectorAll(".match-item").forEach((el) => {
    el.addEventListener("click", () => selectMatch(Number(el.dataset.id)));
  });
}

async function selectMatch(id) {
  state.selectedId = id;
  state.selectedDeckFamily = null;
  $("deckOverview").classList.add("hidden");
  renderMatchList();
  try {
    const match = await api(`/api/matches/${id}`);
    state.currentMatch = match;
    renderMatchDetail(match);
  } catch (err) {
    showToast(`Maç yüklenemedi: ${err.message}`);
  }
}

async function selectDeckOverview(family, crossTarget, concreteDeck) {
  // Farkli bir desteye gecilirken onceki aktif sohbet akislarini temiz sekilde iptal et
  if (state.overviewCtx.family !== family) {
    state.trendResultFilter = null;
    state.trendCustomFilter = null;
    ["coaching", "deckbuilder"].forEach((sc) => {
      if (state.chatAbort[sc]) {
        state.chatAbort[sc].abort();
        state.chatAbort[sc] = null;
      }
      state.chatBusy[sc] = false;
      const els = chatEls(sc);
      if (els.sendBtn) els.sendBtn.disabled = false;
      if (els.stopBtn) els.stopBtn.classList.add("hidden");
      if (els.live) els.live.classList.add("hidden");
    });
  }
  state.selectedDeckFamily = family;
  state.selectedRecDeck = concreteDeck;
  state.recFamilyVersions = [];
  state.selectedId = null;
  state.overviewCtx = { family, crossTarget, concreteDeck };
  state.lastOverviewArgs = { family, crossTarget, concreteDeck };
  const loadTok = ++state.chatLoadToken;
  $("emptyDetail").classList.add("hidden");
  $("matchDetail").classList.add("hidden");
  $("deckOverview").classList.remove("hidden");
  updateChatVersionBadges();
  renderMatchList();

  const items = (state.matches || []).filter((m) => (m.deck_family || m.deck_name || "Bilinmeyen Deste") === family);
  const wins = items.filter((m) => m.winner === "SEN").length;
  const losses = items.filter((m) => m.winner === "RAKIP").length;
  const wr = items.length ? Math.round((wins / items.length) * 100) : 0;
  const analyzed = items.filter((m) => m.has_analysis).length;
  const floods = items.filter((m) => m.stats?.mana_status === "flood").length;
  const screws = items.filter((m) => m.stats?.mana_status === "screw").length;
  const avgTurns = items.length ? (items.reduce((a, m) => a + (m.turns || 0), 0) / items.length).toFixed(1) : "0";

  $("ovDeckName").textContent = family;
  const wrBadge = $("ovWinrateBadge");
  wrBadge.className = "badge " + (wr >= 50 ? "badge-win" : "badge-loss");
  wrBadge.textContent = `%${wr} (${wins}G / ${losses}M)`;

  $("ovStatsGrid").innerHTML = `
    <div class="stat-box">
      <div class="stat-label">Toplam Maç</div>
      <div class="stat-val">${items.length} maç (${analyzed} analizli)</div>
    </div>
    <div class="stat-box">
      <div class="stat-label">Kazanma Oranı</div>
      <div class="stat-val">${wins}G / ${losses}M (%${wr})</div>
    </div>
    <div class="stat-box">
      <div class="stat-label">Ort. Tur</div>
      <div class="stat-val">${avgTurns} tur</div>
    </div>
    <div class="stat-box">
      <div class="stat-label">Mana Dengesi</div>
      <div class="stat-val">Flood: ${floods} / Screw: ${screws}</div>
    </div>
  `;

  // Surum kirilimi (A/B)
  const famObj = (state.families || []).find((f) => f.family === family);
  const versions = famObj?.versions || [];
  if (versions.length > 1) {
    $("ovVersionsRow").classList.remove("hidden");
    $("ovVersionsChips").innerHTML = versions
      .map((v) => {
        const vwr = v.total ? Math.round((v.wins / v.total) * 100) : 0;
        return `<span class="chip"><strong>${escapeHtml(v.version)}:</strong> ${v.wins}G/${v.losses}M (%${vwr})</span>`;
      })
      .join("");
  } else {
    $("ovVersionsRow").classList.add("hidden");
  }

  $("ovRunReportBtn").onclick = () => openDeckAdvisorModal(crossTarget, false, "report");
  $("ovOpenHubBtn").onclick = () => openDeckAdvisorModal(crossTarget, false, "compare");

  // Ozet + Kart Onerisi + Deste Ailesi Kutulari/Farklari + Kart Sozlugu paralel yukle
  const { cross_label } = parseAdvisorSelection(crossTarget);
  try {
    const [insRes, recRes, treeRes, knownRes] = await Promise.all([
      api(`/api/insights/cross/latest${cross_label ? `?deck_name=${encodeURIComponent(cross_label)}` : ""}`).catch(() => ({ insight: null })),
      api(`/api/decks/recommendations/latest?deck_name=${encodeURIComponent(concreteDeck)}&strict=true`).catch(() => ({ recommendation: null, family_versions: [] })),
      api(`/api/decks/family-tree?deck_family=${encodeURIComponent(family)}`).catch(() => ({ versions: [] })),
      api(`/api/decks/known-cards?deck_family=${encodeURIComponent(family)}`).catch(() => ({ cards: [] })),
    ]);
    if (loadTok !== state.chatLoadToken) return;

    state.recFamilyVersions = recRes.family_versions || [];
    const extraNames = [...(knownRes.cards || [])];
    for (const v of treeRes.versions || []) {
      for (const c of v.cards || []) extraNames.push(c.name);
    }
    for (const t of recRes.recommendation?.tiers || []) {
      for (const c of t.cuts || []) extraNames.push(c.name);
      for (const a of t.adds || []) extraNames.push(a.name);
      for (const ms of t.missing || []) extraNames.push(ms.name);
    }
    registerCardNames(extraNames, true);

    renderDeckTrendChart($("ovTrendCard"), items);
    renderCrossInsightInto($("ovSummaryContent"), insRes.insight, cross_label, items);
    renderDeckRecommendationInto($("ovRecsContent"), recRes.recommendation, concreteDeck, items, state.recFamilyVersions);
    renderDeckFamilyView($("ovCardsContent"), treeRes, concreteDeck);
    await Promise.all([
      loadDeckChat(family, "coaching", loadTok),
      loadDeckChat(family, "deckbuilder", loadTok),
    ]);
  } catch (err) {
    showToast(`Deste özeti yüklenemedi: ${err.message}`);
  }
}

function renderMatchDetail(m) {
  $("emptyDetail").classList.add("hidden");
  $("matchDetail").classList.remove("hidden");

  const isWin = m.winner === "SEN";
  const badge = $("detailResultBadge");
  badge.className = "badge " + (isWin ? "badge-win" : "badge-loss");
  badge.textContent = isWin ? "GALİBİYET" : m.winner === "RAKIP" ? "MAĞLUBİYET" : "BELİRSİZ";

  $("detailDeckName").textContent = m.deck_name || "Bilinmeyen Deste";
  const st = m.stats || {};
  const manaBadge = $("detailManaBadge");
  manaBadge.className =
    "badge " + (st.mana_status === "flood" || st.mana_status === "screw" ? "badge-warn" : "badge-neutral");
  manaBadge.textContent =
    st.mana_status === "flood" ? "Mana Flood" : st.mana_status === "screw" ? "Mana Screw" : "Dengeli Mana";

  const gapNote =
    m.state_gaps || m.lost_annotations
      ? ` • ⚠ Eksik durum: ${m.state_gaps}`
      : " • ✓ Tam log";
  $("detailMeta").textContent =
    `${fmtDate(m.start_time)} • ${m.turns} tur (${fmtDuration(m.seconds)}) • Başlayan: ${m.starting_player || "-"} • Bitiş: ${m.end_reason || "-"}${gapNote}`;

  $("detailStatsGrid").innerHTML = `
    <div class="stat-box">
      <div class="stat-label">Son Canlar</div>
      <div class="stat-val">SEN ${m.final_life_me ?? "-"} / RAKİP ${m.final_life_opp ?? "-"}</div>
    </div>
    <div class="stat-box">
      <div class="stat-label">Açılış Toprağı</div>
      <div class="stat-val">${st.opening_lands ?? 0} toprak / ${st.opening_spells ?? 0} büyü</div>
    </div>
    <div class="stat-box">
      <div class="stat-label">Çekilen Toprak</div>
      <div class="stat-val">${st.drawn_lands ?? 0} / ${st.total_draws ?? 0} çekiş</div>
    </div>
    <div class="stat-box">
      <div class="stat-label">Oynanan Büyü</div>
      <div class="stat-val">SEN ${st.spells_cast_me ?? 0} / RAKİP ${st.spells_cast_opp ?? 0}</div>
    </div>
  `;

  const matchCardNames = [
    ...(m.deck_list || []).map((c) => c.name),
    ...Object.keys(m.card_texts || {}),
    ...(m.opening_hand || []),
    ...(m.events || []).map((e) => e.card).filter(Boolean),
  ];
  registerCardNames(matchCardNames, false);

  $("detailOpeningHand").innerHTML = (m.opening_hand || [])
    .map((c) => `<span class="chip" data-card-preview="${escapeHtml(c)}">${escapeHtml(c)}</span>`)
    .join("");

  renderCoachPanel(m);
  renderTimeline(m);
  renderDeck(m);
}

function renderFallbackModelBadge(actualModel, configuredModel) {
  if (
    actualModel === "gemini-3.5-flash-lite" &&
    configuredModel &&
    configuredModel !== "gemini-3.5-flash-lite"
  ) {
    return `<span class="badge badge-warn fallback-model-pill" title="Seçili model (${escapeHtml(
      configuredModel
    )}) yoğunluk/kota nedeniyle yanıt veremediği için yedek Flash-Lite kullanıldı">⚡ Yedek model</span>`;
  }
  return "";
}

function renderCoachPanel(m) {
  const a = m.analysis;
  $("coachLoading").classList.add("hidden");
  $("analyzeBtn").disabled = false;

  if (!a) {
    $("coachEmpty").classList.remove("hidden");
    $("coachResult").classList.add("hidden");
    $("analyzeBtn").textContent = "✦ Maçı Analiz Et";
    $("coachModelInfo").textContent = `Tekli maç modeli: ${state.matchModel} • Yerel kart metinleri ve görülen rakip elleri dahil edilir.`;
    return;
  }

  $("coachEmpty").classList.add("hidden");
  $("coachResult").classList.remove("hidden");
  $("analyzeBtn").textContent = "↻ Yeniden Analiz Et";
  const fbBadge = renderFallbackModelBadge(a.model, state.matchModel);
  $("coachModelInfo").innerHTML = `Analiz modeli: ${escapeHtml(a.model)} ${fbBadge} • ${escapeHtml(fmtDate(a.created_at))}`;

  $("coachVerdict").innerHTML = richText(a.verdict || "");
  $("coachTakeaway").innerHTML = richText(a.single_takeaway || "");
  $("coachDeckNote").innerHTML = richText(a.deck_note || "");

  $("coachReasons").innerHTML = (a.main_reasons || [])
    .map((r) => {
      const impCls =
        r.impact === "yuksek" ? "badge-loss" : r.impact === "orta" ? "badge-warn" : "badge-neutral";
      return `
        <div class="reason-item">
          <div class="reason-head">
            <span class="reason-title">${richText(r.title)}</span>
            <span class="badge ${impCls}">${escapeHtml(r.impact)}</span>
          </div>
          <p class="reason-detail">${richText(r.detail)}</p>
        </div>
      `;
    })
    .join("");

  $("coachMoments").innerHTML = (a.critical_moments || [])
    .map((cm) => {
      const refs = cm.turn && m.id ? [{ matchId: m.id, turn: Number(cm.turn) }] : [];
      const sceneSlot = refs.length
        ? `<div class="scene-strip" data-scene-refs='${escapeHtml(JSON.stringify(refs))}'></div>`
        : "";
      return `
      <div class="moment-item">
        <div class="moment-turn">TUR ${cm.turn}</div>
        <p class="moment-what">${richText(cm.what_happened)}</p>
        <p class="moment-better">↳ Daha iyi çizgi: ${richText(cm.better_play)}</p>
        ${sceneSlot}
      </div>
    `;
    })
    .join("");

  hydrateTurnScenes($("coachMoments"));
  renderQaList(m.qa || []);
}

function renderQaList(qa) {
  $("qaHistory").innerHTML = qa
    .map(
      (item) => `
      <div class="qa-pair">
        <div class="qa-q">Soru: ${escapeHtml(item.question)}</div>
        <div class="qa-a">${formatChatText(item.answer)}</div>
      </div>
    `
    )
    .join("");
}

function renderTimeline(m) {
  const events = m.events || [];
  const hands = m.hands_by_turn || {};
  const revealedByTurn = {};
  for (const r of m.revealed_opp_hands || []) {
    revealedByTurn[r.turn] = revealedByTurn[r.turn] || [];
    revealedByTurn[r.turn].push(r.cards);
  }

  const turns = [];
  let cur = null;
  for (const ev of events) {
    if (!cur || cur.turn !== ev.turn) {
      cur = { turn: ev.turn, activePlayer: ev.activePlayer, events: [] };
      turns.push(cur);
    }
    cur.events.push(ev);
  }

  $("timelineContainer").innerHTML = turns
    .map((t) => {
      const revHtml = (revealedByTurn[t.turn] || [])
        .map(
          (cards) =>
            `<div class="revealed-banner">👁 Görülen Rakip Eli (Tur ${t.turn}): ${cards
              .map((c) => `<span class="card-ref" data-card-preview="${escapeHtml(c)}">${escapeHtml(c)}</span>`)
              .join(" ")}</div>`
        )
        .join("");

      const evRows = t.events
        .map((e) => {
          const targets = e.targets?.length ? `HEDEF: ${e.targets.join(", ")}` : "";
          const mana =
            e.manaPaid?.length && e.kind !== "Mana"
              ? `MANA: ${e.manaPaid.map((x) => `{${x.color}} ${x.source}`).join(", ")}`
              : "";
          const extra = [targets, mana].filter(Boolean).join(" • ");
          return `
            <div class="event-row">
              <span class="event-time">${fmtDuration(e.seconds)}</span>
              <span class="event-phase">${escapeHtml(e.phase || "")}</span>
              <span class="event-text">${richText(e.text)}${
            extra ? `<span class="event-extra">(${richText(extra)})</span>` : ""
          }</span>
            </div>
          `;
        })
        .join("");

      const hand = hands[String(t.turn)];
      const handHtml = hand
        ? `<div class="turn-hand"><strong>Tur sonu elin:</strong> ${hand
            .map((c) => `<span class="scene-mini-pill" data-card-preview="${escapeHtml(c)}">${escapeHtml(c)}</span>`)
            .join(" ")}</div>`
        : "";

      return `
        <div class="turn-card" data-turn="${t.turn}">
          <div class="turn-header ${t.activePlayer === "SEN" ? "me" : "opp"}">
            <span>TUR ${t.turn} (${escapeHtml(t.activePlayer || "-")})</span>
          </div>
          ${revHtml}
          <div class="turn-events">${evRows}</div>
          ${handHtml}
        </div>
      `;
    })
    .join("");
}

function renderDeckInto(container, m) {
  const list = m.deck_list || [];
  const cardTexts = m.card_texts || {};
  if (!list.length) {
    container.innerHTML =
      '<div class="muted">Bu maç için logda deste listesi bulunamadı.</div>';
    return;
  }
  const total = list.reduce((acc, c) => acc + c.qty, 0);
  container.innerHTML =
    `<div style="grid-column:1/-1;margin-bottom:2px" class="muted">Toplam ${total} kart (büyütmek için kartın üzerine gel)</div>` +
    list
      .map((c) => {
        const info = cardTexts[c.name] || {};
        return `
          <div class="deck-card-tile" data-card-preview="${escapeHtml(c.name)}">
            <div class="deck-card-img-wrap is-loading">
              <img src="${cardImgUrl(c.name)}" alt="${escapeHtml(c.name)}" loading="lazy" />
              <span class="deck-qty-badge">${c.qty}x</span>
            </div>
            <div class="deck-card-caption">
              <span class="deck-card-name" title="${escapeHtml(c.name)}">${escapeHtml(c.name)}</span>
              <span class="muted">${escapeHtml(info.manaCost || "")}</span>
            </div>
          </div>
        `;
      })
      .join("");
}

function renderDeck(m) {
  renderDeckInto($("deckContainer"), m);
}

function renderManaPipsHtml(colors) {
  return (colors || ["C"])
    .map((c) => `<span class="mana-pip pip-${escapeHtml(c)}" title="${escapeHtml(c)}">${escapeHtml(c)}</span>`)
    .join("");
}

function renderTrendDrawerHtml(familyMatches) {
  let label = "";
  let rows = [];
  if (state.trendCustomFilter) {
    label = state.trendCustomFilter.label;
    const ids = new Set(state.trendCustomFilter.ids || []);
    rows = familyMatches.filter((m) => ids.has(m.id));
  } else if (state.trendResultFilter === "SEN") {
    label = "Galibiyetler";
    rows = familyMatches.filter((m) => m.winner === "SEN");
  } else if (state.trendResultFilter === "RAKIP") {
    label = "Mağlubiyetler";
    rows = familyMatches.filter((m) => m.winner === "RAKIP");
  } else {
    return "";
  }
  const ordered = rows.slice().sort((a, b) => (b.start_time || "").localeCompare(a.start_time || "") || b.id - a.id);
  const body = ordered.length
    ? ordered
        .map((m) => {
          const isWin = m.winner === "SEN";
          const mana = m.stats?.mana_status || "balanced";
          const manaLabel = mana === "flood" ? "Flood" : mana === "screw" ? "Screw" : "Dengeli";
          const comment = m.analysis_verdict || m.analysis_takeaway || "";
          const commentHtml = comment
            ? `<div class="trend-match-comment">✦ ${richText(comment)}</div>`
            : `<div class="muted" style="font-size:0.75rem">Henüz AI yorumu yok — detay için tıkla.</div>`;
          return `
            <div class="trend-match-row ${isWin ? "win" : "loss"}" data-drawer-match-id="${m.id}">
              <div class="trend-match-top">
                <span><strong>#${m.id}</strong> • ${escapeHtml(fmtDate(m.start_time))} • ${escapeHtml(m.deck_version || "Orijinal")}</span>
                <span style="display:inline-flex;gap:5px;align-items:center">
                  <span class="badge ${mana === "balanced" ? "badge-neutral" : "badge-warn"}">${manaLabel}</span>
                  <span class="badge badge-neutral">${m.turns} tur</span>
                  <span class="badge ${isWin ? "badge-win" : "badge-loss"}">${isWin ? "GALİBİYET" : "MAĞLUBİYET"}</span>
                </span>
              </div>
              ${commentHtml}
            </div>`;
        })
        .join("")
    : '<div class="muted" style="font-size:0.8rem">Bu filtrede maç bulunamadı.</div>';

  return `
    <div class="trend-match-drawer">
      <div class="trend-drawer-head">
        <span>${escapeHtml(label)} (${ordered.length} maç)</span>
        <button type="button" class="btn btn-secondary btn-xs" id="closeTrendDrawerBtn">Kapat ✕</button>
      </div>
      ${body}
    </div>
  `;
}

function renderBarRowHtml(key, label, items, activeKey) {
  const w = items.filter((m) => m.winner === "SEN").length;
  const l = items.filter((m) => m.winner === "RAKIP").length;
  const tot = w + l;
  const wr = tot ? Math.round((w / tot) * 100) : 0;
  const wp = tot ? (w / tot) * 100 : 0;
  const lp = tot ? (l / tot) * 100 : 0;
  const isAct = activeKey === key;
  return `
    <div class="bar-row ${isAct ? "active" : ""}" data-bar-key="${escapeHtml(key)}">
      <div class="bar-row-head">
        <strong>${escapeHtml(label)}</strong>
        <span class="muted">${tot ? `${w}G / ${l}M (%${wr})` : "0 maç"}</span>
      </div>
      <div class="bar-track">
        ${wp > 0 ? `<div class="bar-fill-win" style="width:${wp.toFixed(1)}%"></div>` : ""}
        ${lp > 0 ? `<div class="bar-fill-loss" style="width:${lp.toFixed(1)}%"></div>` : ""}
      </div>
    </div>
  `;
}

function renderDeckTrendChart(container, familyMatches) {
  if (!container) return;
  const finished = (familyMatches || [])
    .filter((m) => m.winner === "SEN" || m.winner === "RAKIP")
    .slice()
    .sort((a, b) => {
      const ta = a.start_time || "";
      const tb = b.start_time || "";
      if (ta !== tb) return ta.localeCompare(tb);
      return (a.id || 0) - (b.id || 0);
    });

  if (finished.length < 2) {
    container.classList.add("hidden");
    container.innerHTML = "";
    return;
  }
  container.classList.remove("hidden");

  let wins = 0;
  let losses = 0;
  const pts = finished.map((m, idx) => {
    const isWin = m.winner === "SEN";
    if (isWin) wins += 1;
    else losses += 1;
    const total = idx + 1;
    return {
      idx,
      m,
      isWin,
      wins,
      losses,
      wr: Math.round((wins / total) * 100),
      net: wins - losses,
      version: m.deck_version || "Orijinal",
    };
  });

  const lastWin = pts[pts.length - 1].isWin;
  let streak = 0;
  for (let i = pts.length - 1; i >= 0; i -= 1) {
    if (pts[i].isWin === lastWin) streak += 1;
    else break;
  }
  const streakCls = lastWin ? "badge-win" : "badge-loss";
  const streakTxt = `${streak} ${lastWin ? "G" : "M"} serisi`;
  const mode = ["wr", "net", "breakdown", "turns"].includes(state.trendMode) ? state.trendMode : "wr";
  const activeBarKey = state.trendCustomFilter?.key || "";
  const barBuckets = new Map();

  let mainBodyHtml = "";
  let hasTransitions = false;

  if (mode === "wr" || mode === "net") {
    const W = 680;
    const H = 185;
    const padL = 42;
    const padR = 20;
    const padT = 22;
    const padB = 28;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const xOf = (i) => padL + (pts.length === 1 ? plotW / 2 : (i / (pts.length - 1)) * plotW);

    let yMin = 0;
    let yMax = 100;
    let midVal = 50;
    let yLabels = [];
    if (mode === "wr") {
      yLabels = [
        { v: 100, label: "%100" },
        { v: 50, label: "%50", dash: true },
        { v: 0, label: "%0" },
      ];
    } else {
      const vals = pts.map((p) => p.net).concat([0]);
      yMin = Math.min(...vals, -1);
      yMax = Math.max(...vals, 1);
      midVal = 0;
      yLabels = [
        { v: yMax, label: `${yMax > 0 ? "+" : ""}${yMax}` },
        { v: 0, label: "0", dash: true },
        { v: yMin, label: `${yMin > 0 ? "+" : ""}${yMin}` },
      ];
    }
    const yOf = (v) => padT + ((yMax - v) / Math.max(1, yMax - yMin)) * plotH;
    const valOf = (p) => (mode === "wr" ? p.wr : p.net);
    const coords = pts.map((p) => ({ x: xOf(p.idx), y: yOf(valOf(p)), p }));
    const linePath = coords.map((c, i) => `${i === 0 ? "M" : "L"}${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
    const baseY = mode === "wr" ? yOf(0) : yOf(midVal);
    const areaPath =
      `${linePath} L${coords[coords.length - 1].x.toFixed(1)},${baseY.toFixed(1)} ` +
      `L${coords[0].x.toFixed(1)},${baseY.toFixed(1)} Z`;

    const transitions = [];
    for (let i = 1; i < pts.length; i += 1) {
      if (pts[i].version !== pts[i - 1].version) {
        transitions.push({ x: (xOf(i - 1) + xOf(i)) / 2, label: pts[i].version });
      }
    }
    hasTransitions = transitions.length > 0;

    const gridHtml = yLabels
      .map((yl) => {
        const yy = yOf(yl.v).toFixed(1);
        return `
          <line x1="${padL}" y1="${yy}" x2="${W - padR}" y2="${yy}"
                stroke="${yl.dash ? "rgba(217,169,75,0.45)" : "rgba(139,155,176,0.22)"}"
                stroke-dasharray="${yl.dash ? "4 4" : "2 3"}" stroke-width="1" />
          <text x="${padL - 6}" y="${Number(yy) + 4}" text-anchor="end" fill="#8b9bb0" font-size="10">${yl.label}</text>
        `;
      })
      .join("");

    const transHtml = transitions
      .map((t) => {
        const nearRight = t.x > W - 92;
        const tx = nearRight ? t.x - 4 : t.x + 4;
        const anchor = nearRight ? "end" : "start";
        return `
          <line x1="${t.x.toFixed(1)}" y1="${padT}" x2="${t.x.toFixed(1)}" y2="${H - padB}"
                stroke="rgba(217,169,75,0.6)" stroke-dasharray="3 3" stroke-width="1.2" />
          <text x="${tx.toFixed(1)}" y="${padT + 10}" text-anchor="${anchor}" fill="#d9a94b" font-size="9.5" font-weight="700">${escapeHtml(t.label)}</text>
        `;
      })
      .join("");

    const dotsHtml = coords
      .map(
        (c) => `
        <circle class="trend-dot" data-pt-idx="${c.p.idx}"
                cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="4.8"
                fill="${c.p.isWin ? "#3fb950" : "#f85149"}"
                stroke="#0b0f14" stroke-width="1.6" />
      `
      )
      .join("");

    const firstLbl = fmtDate(pts[0].m.start_time).slice(5, 10) || "#1";
    const lastLbl = fmtDate(pts[pts.length - 1].m.start_time).slice(5, 10) || `#${pts.length}`;

    mainBodyHtml = `
      <div class="trend-svg-wrap">
        <svg class="trend-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">
          <defs>
            <linearGradient id="trendGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stop-color="#58a6ff" stop-opacity="0.28" />
              <stop offset="100%" stop-color="#58a6ff" stop-opacity="0.02" />
            </linearGradient>
          </defs>
          ${gridHtml}
          ${transHtml}
          <path d="${areaPath}" fill="url(#trendGrad)" />
          <path d="${linePath}" fill="none" stroke="#58a6ff" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round" />
          ${dotsHtml}
          <text x="${padL}" y="${H - 8}" fill="#8b9bb0" font-size="10">${escapeHtml(firstLbl)} (1. maç)</text>
          <text x="${W - padR}" y="${H - 8}" text-anchor="end" fill="#8b9bb0" font-size="10">${escapeHtml(lastLbl)} (${pts.length}. maç)</text>
        </svg>
        <div class="trend-tooltip hidden"></div>
      </div>
    `;
  } else if (mode === "breakdown") {
    const byVer = new Map();
    finished.forEach((m) => {
      const v = m.deck_version || "Orijinal";
      if (!byVer.has(v)) byVer.set(v, []);
      byVer.get(v).push(m);
    });
    const verRows = Array.from(byVer.entries())
      .map(([v, list]) => {
        const key = `ver:${v}`;
        barBuckets.set(key, { label: `Sürüm: ${v}`, ids: list.map((x) => x.id) });
        return renderBarRowHtml(key, v, list, activeBarKey);
      })
      .join("");

    const manaGroups = [
      ["mana:balanced", "Dengeli Mana", finished.filter((m) => (m.stats?.mana_status || "balanced") === "balanced")],
      ["mana:screw", "Mana Screw", finished.filter((m) => m.stats?.mana_status === "screw")],
      ["mana:flood", "Mana Flood", finished.filter((m) => m.stats?.mana_status === "flood")],
    ];
    const manaRows = manaGroups
      .map(([key, lbl, list]) => {
        barBuckets.set(key, { label: lbl, ids: list.map((x) => x.id) });
        return renderBarRowHtml(key, lbl, list, activeBarKey);
      })
      .join("");

    const playGroups = [
      ["play:SEN", "Önce Başlayan (Play)", finished.filter((m) => m.starting_player === "SEN")],
      ["play:RAKIP", "Sonra Başlayan (Draw)", finished.filter((m) => m.starting_player === "RAKIP")],
    ];
    const playRows = playGroups
      .map(([key, lbl, list]) => {
        barBuckets.set(key, { label: lbl, ids: list.map((x) => x.id) });
        return renderBarRowHtml(key, lbl, list, activeBarKey);
      })
      .join("");

    mainBodyHtml = `
      <div class="bar-chart-grid">
        <div class="bar-chart-box"><h5>Sürüm Bazında</h5>${verRows}</div>
        <div class="bar-chart-box"><h5>Mana Durumu</h5>${manaRows}</div>
        <div class="bar-chart-box"><h5>Başlama Sırası</h5>${playRows}</div>
      </div>
    `;
  } else {
    const turnGroups = [
      ["turn:1-5", "1–5 Tur (Hızlı)", finished.filter((m) => (m.turns || 0) <= 5)],
      ["turn:6-9", "6–9 Tur (Orta)", finished.filter((m) => (m.turns || 0) >= 6 && (m.turns || 0) <= 9)],
      ["turn:10-13", "10–13 Tur (Uzun)", finished.filter((m) => (m.turns || 0) >= 10 && (m.turns || 0) <= 13)],
      ["turn:14+", "14+ Tur (Geç Oyun)", finished.filter((m) => (m.turns || 0) >= 14)],
    ];
    const turnRows = turnGroups
      .map(([key, lbl, list]) => {
        barBuckets.set(key, { label: lbl, ids: list.map((x) => x.id) });
        return renderBarRowHtml(key, lbl, list, activeBarKey);
      })
      .join("");
    mainBodyHtml = `<div class="bar-chart-box"><h5>Maç Süresi / Tur Aralığına Göre Kazanma Oranı (detay için tıkla)</h5>${turnRows}</div>`;
  }

  container.innerHTML = `
    <div class="trend-head">
      <div class="trend-title-row">
        <h4>📈 Kazanma / Kaybetme Grafikleri</h4>
        <span class="badge ${streakCls}">${streakTxt}</span>
        <span class="badge badge-neutral">${pts.length} maç</span>
      </div>
      <div class="view-toggle" role="group" aria-label="Grafik modu">
        <button type="button" class="toggle-btn ${mode === "wr" ? "active" : ""}" data-trend-mode="wr">Kazanma (%)</button>
        <button type="button" class="toggle-btn ${mode === "net" ? "active" : ""}" data-trend-mode="net">Net Skor</button>
        <button type="button" class="toggle-btn ${mode === "breakdown" ? "active" : ""}" data-trend-mode="breakdown">Sürüm & Mana</button>
        <button type="button" class="toggle-btn ${mode === "turns" ? "active" : ""}" data-trend-mode="turns">Tur Dağılımı</button>
      </div>
    </div>
    ${mainBodyHtml}
    <div class="trend-legend">
      <div class="trend-legend-items">
        <button type="button" class="trend-filter-btn ${state.trendResultFilter === "SEN" ? "active" : ""}" data-result-filter="SEN">
          <span class="trend-swatch" style="background:#3fb950"></span>Galibiyet (${wins})
        </button>
        <button type="button" class="trend-filter-btn ${state.trendResultFilter === "RAKIP" ? "active" : ""}" data-result-filter="RAKIP">
          <span class="trend-swatch" style="background:#f85149"></span>Mağlubiyet (${losses})
        </button>
        ${hasTransitions ? '<span><span class="trend-swatch" style="background:#d9a94b"></span>Sürüm geçişi</span>' : ""}
      </div>
      <span>Maç özetleri ve yorumlar için Galibiyet/Mağlubiyet'e veya çubuğa tıkla</span>
    </div>
    ${renderTrendDrawerHtml(finished)}
  `;

  container.querySelectorAll("[data-trend-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.trendMode = btn.dataset.trendMode;
      state.trendCustomFilter = null;
      renderDeckTrendChart(container, familyMatches);
    });
  });

  container.querySelectorAll("[data-result-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const f = btn.dataset.resultFilter;
      state.trendCustomFilter = null;
      state.trendResultFilter = state.trendResultFilter === f ? null : f;
      renderDeckTrendChart(container, familyMatches);
    });
  });

  container.querySelectorAll("[data-bar-key]").forEach((row) => {
    row.addEventListener("click", () => {
      const k = row.dataset.barKey;
      const b = barBuckets.get(k);
      if (!b) return;
      state.trendResultFilter = null;
      if (state.trendCustomFilter?.key === k) state.trendCustomFilter = null;
      else state.trendCustomFilter = { key: k, label: b.label, ids: b.ids };
      renderDeckTrendChart(container, familyMatches);
    });
  });

  container.querySelector("#closeTrendDrawerBtn")?.addEventListener("click", () => {
    state.trendResultFilter = null;
    state.trendCustomFilter = null;
    renderDeckTrendChart(container, familyMatches);
  });

  container.querySelectorAll("[data-drawer-match-id]").forEach((row) => {
    row.addEventListener("click", () => selectMatch(Number(row.dataset.drawerMatchId)));
  });

  const wrap = container.querySelector(".trend-svg-wrap");
  const tooltip = container.querySelector(".trend-tooltip");
  if (wrap && tooltip) {
    container.querySelectorAll(".trend-dot").forEach((dot) => {
      dot.addEventListener("mouseenter", () => {
        const p = pts[Number(dot.dataset.ptIdx)];
        if (!p) return;
        const netStr = p.net > 0 ? `+${p.net}` : String(p.net);
        const mana = p.m.stats?.mana_status || "dengeli";
        const snippet = p.m.analysis_verdict ? `<br><em>✦ ${escapeHtml(p.m.analysis_verdict.slice(0, 110))}</em>` : "";
        tooltip.innerHTML =
          `<strong>#${p.m.id} • ${escapeHtml(fmtDate(p.m.start_time))}</strong><br>` +
          `${escapeHtml(p.version)} • <span style="color:${p.isWin ? "#3fb950" : "#f85149"};font-weight:700">${p.isWin ? "GALİBİYET" : "MAĞLUBİYET"}</span><br>` +
          `${p.m.turns} tur • Mana: ${escapeHtml(mana)}<br>` +
          `Toplam: <strong>%${p.wr}</strong> (${p.wins}G/${p.losses}M • Net ${netStr})${snippet}`;
        tooltip.classList.remove("hidden");
        const wr = wrap.getBoundingClientRect();
        const dr = dot.getBoundingClientRect();
        let left = dr.left - wr.left + 12;
        let top = dr.top - wr.top - 10;
        if (left + 230 > wr.width) left = Math.max(8, dr.left - wr.left - 220);
        if (top < 6) top = 6;
        tooltip.style.left = `${left}px`;
        tooltip.style.top = `${top}px`;
      });
      dot.addEventListener("mouseleave", () => tooltip.classList.add("hidden"));
      dot.addEventListener("click", () => {
        const p = pts[Number(dot.dataset.ptIdx)];
        if (p?.m?.id) selectMatch(p.m.id);
      });
    });
  }
}

function renderDeckFamilyView(container, tree, initialActiveName = "") {
  const versions = tree?.versions || [];
  if (!versions.length) {
    container.innerHTML = '<div class="muted">Bu deste ailesi için kart listesi bulunamadı.</div>';
    return;
  }

  let activeVer =
    versions.find((v) => v.name === initialActiveName) ||
    versions.find((v) => !v.is_base && v.source === "played") ||
    versions[0];

  const baseVer = versions.find((v) => v.is_base) || versions[0];
  const derivedVersions = versions.filter((v) => !v.is_base);

  function boxHtml(v) {
    const isAct = activeVer && v.name === activeVer.name;
    const roleLabel = v.is_base ? "Ana Deste" : v.version || "Alt Sürüm";
    const wrTxt =
      v.total > 0
        ? `${v.wins}G/${v.losses}M (%${v.winrate})`
        : v.source === "arena"
        ? "Arena • Maç yok"
        : "Maç yok";
    const remCount = (v.diff_from_base?.removed || []).reduce((a, x) => a + x.qty, 0);
    const addCount = (v.diff_from_base?.added || []).reduce((a, x) => a + x.qty, 0);
    const diffChip = v.is_base
      ? `<span class="mtga-diff-chip">${v.total_cards} kart</span>`
      : remCount || addCount
      ? `<span class="mtga-diff-chip changed">+${addCount} / -${remCount} kart</span>`
      : `<span class="mtga-diff-chip">Değişiklik yok</span>`;
    const artSrc = v.tile_card_name ? cardArtUrl(v.tile_card_name, v.tile_grp_id) : "";

    const archivedPill =
      v.in_arena === false
        ? `<span class="mtga-archived-badge" title="Arena'dan silinmiş; yerel arşivden gösteriliyor">Arşiv</span>`
        : "";

    return `
      <button type="button" class="mtga-deck-box ${v.is_base ? "is-base" : ""} ${isAct ? "active" : ""}" data-box-name="${escapeHtml(v.name)}" title="${escapeHtml(v.name)}">
        ${artSrc ? `<img class="mtga-deck-box-art" src="${artSrc}" alt="${escapeHtml(v.tile_card_name)}" loading="lazy" />` : ""}
        <div class="mtga-deck-box-scrim">
          <div class="mtga-box-top">
            <span style="display:inline-flex;gap:4px;align-items:center">
              <span class="mtga-role-pill">${escapeHtml(roleLabel)}</span>
              ${archivedPill}
            </span>
            <span class="mana-pips">${renderManaPipsHtml(v.colors)}</span>
          </div>
          <div class="mtga-box-bottom">
            <div class="mtga-box-title">${escapeHtml(v.name)}</div>
            <div class="mtga-box-meta">
              <span>${escapeHtml(wrTxt)}</span>
              ${diffChip}
            </div>
          </div>
        </div>
      </button>
    `;
  }

  function renderSelectedPanel(v) {
    const panel = container.querySelector("#ovSelectedDeckPanel");
    if (!panel || !v) return;

    const rem = v.diff_from_base?.removed || [];
    const add = v.diff_from_base?.added || [];
    let diffHtml = "";
    if (!v.is_base) {
      if (rem.length || add.length) {
        const remHtml = rem.length
          ? rem
              .map(
                (c) => `
                  <div class="swap-item" data-card-preview="${escapeHtml(c.name)}">
                    <div class="swap-thumb-wrap is-loading"><img class="swap-thumb" src="${cardImgUrl(c.name)}" alt="${escapeHtml(c.name)}" loading="lazy" /></div>
                    <div class="swap-body">
                      <strong>-${c.qty} ${escapeHtml(c.name)}</strong>
                      <span class="swap-reason">${c.base_qty}x → ${c.new_qty}x</span>
                    </div>
                  </div>`
              )
              .join("")
          : '<div class="muted">Çıkarılan kart yok.</div>';
        const addHtml = add.length
          ? add
              .map(
                (a) => `
                  <div class="swap-item" data-card-preview="${escapeHtml(a.name)}">
                    <div class="swap-thumb-wrap is-loading"><img class="swap-thumb" src="${cardImgUrl(a.name)}" alt="${escapeHtml(a.name)}" loading="lazy" /></div>
                    <div class="swap-body">
                      <strong>+${a.qty} ${escapeHtml(a.name)}</strong>
                      <span class="swap-reason">${a.base_qty}x → ${a.new_qty}x</span>
                    </div>
                  </div>`
              )
              .join("")
          : '<div class="muted">Eklenen kart yok.</div>';
        diffHtml = `
          <div class="deck-diff-panel">
            <div class="card-kicker" style="color:var(--gold);margin:0">ANA DESTEYE GÖRE FARKLAR (${escapeHtml(baseVer.name)} → ${escapeHtml(v.name)})</div>
            <div class="swap-grid">
              <div class="swap-box cuts"><h5>Çıkarılan / Azaltılan</h5>${remHtml}</div>
              <div class="swap-box adds"><h5>Eklenen / Artırılan</h5>${addHtml}</div>
            </div>
          </div>
        `;
      } else {
        diffHtml = `<div class="deck-diff-panel"><div class="muted">Bu alt sürümün kart listesi ana desteyle birebir aynı.</div></div>`;
      }
    }

    const cardsGridHtml = (v.cards || [])
      .map((c) => {
        const deltaBadge =
          c.diff_delta > 0
            ? `<span class="deck-delta-badge add">+${c.diff_delta}</span>`
            : c.diff_delta < 0
            ? `<span class="deck-delta-badge cut">${c.diff_delta}</span>`
            : "";
        return `
          <div class="deck-card-tile" data-card-preview="${escapeHtml(c.name)}">
            <div class="deck-card-img-wrap is-loading">
              <img src="${cardImgUrl(c.name)}" alt="${escapeHtml(c.name)}" loading="lazy" />
              <span class="deck-qty-badge">${c.qty}x</span>
              ${deltaBadge}
            </div>
            <div class="deck-card-caption">
              <span class="deck-card-name" title="${escapeHtml(c.name)}">${escapeHtml(c.name)}</span>
              <span class="muted">${escapeHtml(c.mana_cost || "")}</span>
            </div>
          </div>
        `;
      })
      .join("");

    const wrBadge =
      v.total > 0
        ? `<span class="badge ${v.winrate >= 50 ? "badge-win" : "badge-loss"}">${v.wins}G / ${v.losses}M (%${v.winrate})</span>`
        : '<span class="badge badge-neutral">Henüz oynanmadı</span>';

    panel.innerHTML = `
      <div class="deck-selected-head">
        <div class="deck-selected-title">
          <span class="badge ${v.is_base ? "badge-gold" : "badge-blue"}">${escapeHtml(v.is_base ? "ANA DESTE" : v.version)}</span>
          <h4>${escapeHtml(v.name)}</h4>
          <span class="badge badge-neutral">${v.total_cards} kart</span>
          <span class="badge badge-neutral">${escapeHtml(v.format || "Standard")}</span>
          ${wrBadge}
        </div>
        <button type="button" class="btn btn-secondary btn-xs" id="ovCopySelectedDeckBtn">📋 Arena Import Kopyala</button>
      </div>
      ${diffHtml}
      <div class="muted" style="font-size:0.8rem">Büyütmek için kartın üzerine gel${!v.is_base ? " • Yeşil rozet ana desteye göre eklenen kopya sayısını gösterir" : ""}</div>
      <div class="deck-grid">${cardsGridHtml}</div>
    `;

    panel.querySelector("#ovCopySelectedDeckBtn")?.addEventListener("click", async () => {
      if (!v.arena_export) return;
      const ok = await copyTextSafe(v.arena_export);
      showToast(ok ? `${v.name} Arena Import listesi kopyalandı!` : "Panoya kopyalanamadı.");
    });
  }

  container.innerHTML = `
    <div class="deck-box-shelf">
      <div class="deck-box-section">
        <div class="deck-box-section-label">Ana Deste</div>
        <div class="deck-box-grid">${boxHtml(baseVer)}</div>
      </div>
      ${
        derivedVersions.length
          ? `<div class="deck-box-arrow" aria-hidden="true">→</div>
             <div class="deck-box-section">
               <div class="deck-box-section-label">Üretilen Alt Desteler (${derivedVersions.length})</div>
               <div class="deck-box-grid">${derivedVersions.map(boxHtml).join("")}</div>
             </div>`
          : ""
      }
    </div>
    <div id="ovSelectedDeckPanel" class="deck-selected-panel"></div>
  `;

  renderSelectedPanel(activeVer);

  container.querySelectorAll(".mtga-deck-box").forEach((box) => {
    box.addEventListener("click", () => {
      const target = versions.find((v) => v.name === box.dataset.boxName);
      if (!target) return;
      activeVer = target;
      container.querySelectorAll(".mtga-deck-box").forEach((b) => {
        b.classList.toggle("active", b.dataset.boxName === target.name);
      });
      renderSelectedPanel(target);
    });
  });
}

function renderAbEvalCardHtml(ins) {
  const ve = ins.version_evaluation;
  const vm = ins.version_metrics;
  if (!ve && (!vm || !(vm.versions || []).length)) return "";

  const verdictMeta = {
    koru: { cls: "badge-win", text: "✓ Değişikliği Koru" },
    test_devam: { cls: "badge-blue", text: "🧪 Teste Devam" },
    geri_al: { cls: "badge-loss", text: "↩ Geri Al" },
    karma: { cls: "badge-warn", text: "⚖ Karma Etki" },
  };
  const confMeta = {
    erken: { cls: "badge-warn", text: "Erken Sinyal" },
    orta: { cls: "badge-blue", text: "Orta Örneklem" },
    guclu: { cls: "badge-win", text: "Güçlü Örneklem" },
  };

  const vBadge = ve?.verdict && verdictMeta[ve.verdict]
    ? `<span class="badge ${verdictMeta[ve.verdict].cls}">${verdictMeta[ve.verdict].text}</span>`
    : "";
  const cKey = ve?.confidence || (() => {
    const alts = (vm?.versions || []).filter((x) => !x.is_base);
    return alts.length ? alts[alts.length - 1].confidence : "";
  })();
  const cBadge = cKey && confMeta[cKey]
    ? `<span class="badge ${confMeta[cKey].cls}">${confMeta[cKey].text}</span>`
    : "";

  const versionsHtml = (vm?.versions || [])
    .map((v) => {
      const wrTxt = v.winrate !== null && v.winrate !== undefined ? `%${v.winrate}` : "-";
      const deltaHtml =
        !v.is_base && v.wr_delta !== null && v.wr_delta !== undefined
          ? `<span class="badge ${v.wr_delta > 0 ? "badge-win" : v.wr_delta < 0 ? "badge-loss" : "badge-neutral"}">${
              v.wr_delta > 0 ? "+" : ""
            }${v.wr_delta}%</span>`
          : "";
      const roleCls = v.is_base ? "badge-gold" : "badge-blue";
      const cutsChips = (v.removed || [])
        .map(
          (c) =>
            `<span class="ab-diff-chip cut card-ref" data-card-preview="${escapeHtml(c.name)}">-${c.qty} ${escapeHtml(
              c.name
            )}</span>`
        )
        .join("");
      const addsChips = (v.added || [])
        .map(
          (a) =>
            `<span class="ab-diff-chip add card-ref" data-card-preview="${escapeHtml(a.name)}">+${a.qty} ${escapeHtml(
              a.name
            )}</span>`
        )
        .join("");
      const diffHtml =
        !v.is_base && (cutsChips || addsChips)
          ? `<div class="ab-diff-row">${cutsChips}${addsChips}</div>`
          : "";
      const usageHtml = (v.added_card_usage || []).length
        ? `<div class="ab-usage-list">${(v.added_card_usage || [])
            .map((u) => {
              const turnNote = (u.sample_turns || []).length ? ` (${escapeHtml(u.sample_turns.join(", "))})` : "";
              return `<div>• <span class="card-ref" data-card-preview="${escapeHtml(u.name)}">${escapeHtml(
                u.name
              )}</span>: ${u.seen_matches}/${u.total_matches} maçta görüldü, ${u.cast_count}x oynandı${turnNote}</div>`;
            })
            .join("")}</div>`
        : "";
      return `
        <div class="ab-ver-row ${v.is_base ? "is-base" : ""}">
          <div class="ab-ver-top">
            <span style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span class="badge ${roleCls}">${escapeHtml(v.is_base ? "ANA" : v.version)}</span>
              <strong style="font-size:0.86rem">${escapeHtml(v.name)}</strong>
            </span>
            <span style="display:inline-flex;align-items:center;gap:5px">
              <strong>${v.wins}G/${v.losses}M (${wrTxt})</strong>
              ${deltaHtml}
            </span>
          </div>
          <div class="ab-ver-stats">
            <span>${v.total_cards || "?"} kart</span>
            <span>• Ort. ${v.avg_turns} tur</span>
            <span>• Flood: ${v.floods} / Screw: ${v.screws}</span>
          </div>
          ${diffHtml}
          ${usageHtml}
        </div>
      `;
    })
    .join("");

  const workedList = (ve?.worked || []).length
    ? `<div class="ab-list-box worked"><h5>İşe Yarayanlar</h5><ul>${(ve.worked || [])
        .map((w) => `<li>${richText(w)}</li>`)
        .join("")}</ul></div>`
    : "";
  const concernsList = (ve?.concerns || []).length
    ? `<div class="ab-list-box concerns"><h5>Dikkat / Eksikler</h5><ul>${(ve.concerns || [])
        .map((c) => `<li>${richText(c)}</li>`)
        .join("")}</ul></div>`
    : "";
  const listsHtml = workedList || concernsList ? `<div class="ab-lists">${workedList}${concernsList}</div>` : "";
  const headlineHtml = ve?.headline ? `<p class="ab-eval-headline">${richText(ve.headline)}</p>` : "";
  const nextStepHtml = ve?.next_step
    ? `<div class="ab-next-step"><strong>Sonraki Adım:</strong> ${richText(ve.next_step)}</div>`
    : "";

  return `
    <div class="ab-eval-card">
      <div class="ab-eval-head">
        <div class="card-kicker" style="color:var(--blue);margin:0">🧪 SÜRÜM DEĞİŞİKLİK ETKİSİ (A/B)</div>
        <div class="ab-eval-badges">${vBadge}${cBadge}</div>
      </div>
      ${headlineHtml}
      ${versionsHtml ? `<div class="ab-ver-grid">${versionsHtml}</div>` : ""}
      ${listsHtml}
      ${nextStepHtml}
    </div>
  `;
}

function renderCrossInsightInto(el, ins, selectedDeck = "", familyMatches = null) {
  if (!ins) {
    const scopeLabel = selectedDeck ? `<strong>${escapeHtml(selectedDeck)}</strong> destesi` : "tüm desteler";
    el.innerHTML =
      `<div class="coach-placeholder">${scopeLabel} için henüz koçluk özeti üretilmedi. <strong>✦ Tam Raporu Çalıştır</strong> butonuna bas.</div>`;
    return;
  }
  let staleBanner = "";
  if (familyMatches && familyMatches.length) {
    const coveredSet = new Set(ins.match_ids || []);
    const newCount = familyMatches.filter((m) => !coveredSet.has(m.id)).length;
    if (newCount > 0) {
      staleBanner = `<div class="warn-banner" style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
        <span>⚠ <strong>Eski özet:</strong> Bu rapor <strong>${escapeHtml(
          ins.deck_name || "-"
        )}</strong> için ${coveredSet.size} maç üzerinden üretildi; o zamandan beri <strong>${newCount} yeni maç</strong> eklendi.</span>
        <button type="button" class="btn btn-gold btn-xs stale-run-report-btn">✦ Şimdi Güncelle</button>
      </div>`;
    }
  }
  const deckBadge = ins.deck_name ? `${escapeHtml(ins.deck_name)} • ` : "Tüm Desteler • ";
  const fbInsBadge = renderFallbackModelBadge(ins.model, state.strategyModel);
  const abCardHtml = renderAbEvalCardHtml(ins);
  el.innerHTML = `
    ${staleBanner}
    <div class="takeaway-card">
      <div class="card-kicker" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">TEK ANA ÖNERİ (${deckBadge}${ins.match_ids.length} MAÇ • ${escapeHtml(ins.model)}) ${fbInsBadge}</div>
      <p style="font-size:1.05rem;font-weight:700">${richText(ins.one_recommendation)}</p>
      <p style="margin-top:8px;color:#c9d5e3">${richText(ins.why_it_matters)}</p>
    </div>
    ${abCardHtml}
    <div class="panel-card">
      <h4>Tekrarlayan Kalıplar</h4>
      <div class="reason-list">
        ${(ins.recurring_patterns || [])
          .map((p) => {
            const refs = extractTurnRefs(`${p.pattern || ""} ${p.evidence || ""}`);
            const sceneSlot = refs.length
              ? `<div class="scene-strip" data-scene-refs='${escapeHtml(JSON.stringify(refs))}'></div>`
              : "";
            return `
          <div class="reason-item">
            <div class="reason-title">${richText(p.pattern)}</div>
            <p class="reason-detail">${richText(p.evidence)}</p>
            ${sceneSlot}
          </div>
        `;
          })
          .join("")}
      </div>
    </div>
    <div class="panel-card deck-note-card">
      <div class="card-kicker">DESTE SİNYALİ</div>
      <p>${richText(ins.deck_signal)}</p>
    </div>
  `;
  el.querySelector(".stale-run-report-btn")?.addEventListener("click", () => {
    openDeckAdvisorModal(state.overviewCtx.crossTarget || "", false, "report");
  });
  hydrateTurnScenes(el);
}

function renderCrossInsight(ins, selectedDeck = "") {
  if (state.selectedDeckFamily && $("ovSummaryContent")) {
    const items = (state.matches || []).filter(
      (m) => (m.deck_family || m.deck_name || "Bilinmeyen Deste") === state.selectedDeckFamily
    );
    renderCrossInsightInto($("ovSummaryContent"), ins, selectedDeck, items);
  }
}

function parseAdvisorSelection(val) {
  if (!val) return { deck_name: null, deck_family: null, cross_label: "", concrete_deck: "" };
  if (val.startsWith("family:")) {
    const fam = val.slice(7);
    const famObj = (state.families || []).find((f) => f.family === fam);
    const latestMatch = (state.matches || []).find((m) => (m.deck_family || m.deck_name) === fam);
    const concrete = latestMatch?.deck_name || famObj?.versions?.[0]?.name || fam;
    return {
      deck_name: null,
      deck_family: fam,
      cross_label: `${fam} (Tum Surumler)`,
      concrete_deck: concrete,
    };
  }
  const dn = val.startsWith("deck:") ? val.slice(5) : val;
  return { deck_name: dn, deck_family: null, cross_label: dn, concrete_deck: dn };
}

async function loadCrossInsightForSelection(selVal) {
  const { cross_label } = parseAdvisorSelection(selVal);
  try {
    const q = cross_label ? `?deck_name=${encodeURIComponent(cross_label)}` : "";
    const res = await api(`/api/insights/cross/latest${q}`);
    renderCrossInsight(res.insight, cross_label);
  } catch {
    renderCrossInsight(null, cross_label);
  }
}

// Event Listeners
document.querySelectorAll("#matchDetail .tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#matchDetail .tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll("#matchDetail .tab-content").forEach((c) => c.classList.remove("active"));
    btn.classList.add("active");
    $(`tab-${btn.dataset.tab}`).classList.add("active");
  });
});

document.querySelectorAll("#ovTabs .tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#ovTabs .tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll("#deckOverview .ov-tab-content").forEach((c) => c.classList.remove("active"));
    btn.classList.add("active");
    $(`ov-tab-${btn.dataset.ovtab}`).classList.add("active");
  });
});

document.querySelectorAll("[data-close]").forEach((el) => {
  el.addEventListener("click", () => $(el.dataset.close).classList.add("hidden"));
});

$("syncBtn").addEventListener("click", async () => {
  $("syncBtn").disabled = true;
  try {
    const res = await api("/api/sync", { method: "POST" });
    if (!res.ok) {
      showToast(`Tarama hatası: ${res.error}`);
    } else {
      showToast(`Tarama tamamlandı: ${res.imported} yeni, ${res.updated} güncellendi.`);
      await loadSummaryAndMatches();
    }
  } catch (err) {
    showToast(`Tarama hatası: ${err.message}`);
  } finally {
    $("syncBtn").disabled = false;
  }
});

$("analyzeBtn").addEventListener("click", async () => {
  if (!state.currentMatch) return;
  if (!state.hasApiKey) {
    openSettingsModal();
    showToast("Önce Gemini API anahtarını gir.");
    return;
  }
  $("analyzeBtn").disabled = true;
  $("coachEmpty").classList.add("hidden");
  $("coachResult").classList.add("hidden");
  $("coachLoading").classList.remove("hidden");

  try {
    const analysis = await api(`/api/matches/${state.currentMatch.id}/analyze`, { method: "POST" });
    state.currentMatch.analysis = analysis;
    renderCoachPanel(state.currentMatch);
    await loadSummaryAndMatches();
    showToast("Maç analizi tamamlandı!");
    refreshQuota();
  } catch (err) {
    refreshQuota();
    $("coachLoading").classList.add("hidden");
    $("analyzeBtn").disabled = false;
    if (state.currentMatch.analysis) $("coachResult").classList.remove("hidden");
    else $("coachEmpty").classList.remove("hidden");
    showToast(err.message, 5000);
  }
});

$("qaForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!state.currentMatch) return;
  const input = $("qaInput");
  const q = input.value.trim();
  if (!q) return;

  $("qaSubmitBtn").disabled = true;
  try {
    const item = await api(`/api/matches/${state.currentMatch.id}/ask`, {
      method: "POST",
      body: JSON.stringify({ question: q }),
    });
    state.currentMatch.qa = [...(state.currentMatch.qa || []), item];
    renderQaList(state.currentMatch.qa);
    input.value = "";
    refreshQuota();
  } catch (err) {
    refreshQuota();
    showToast(err.message, 5000);
  } finally {
    $("qaSubmitBtn").disabled = false;
  }
});

$("backToDeckBtn")?.addEventListener("click", () => {
  if (state.lastOverviewArgs) {
    const { family, crossTarget, concreteDeck } = state.lastOverviewArgs;
    selectDeckOverview(family, crossTarget, concreteDeck);
    return;
  }
  const m = state.currentMatch;
  if (m) {
    const matched = state.matches.find((x) => x.id === m.id);
    const fam = matched?.deck_family || m.deck_name || "Bilinmeyen Deste";
    const concrete = m.deck_name || fam;
    selectDeckOverview(fam, `deck:${concrete}`, concrete);
  }
});

function setSettingsTab(tab) {
  const isGuide = tab === "guide";
  $("settingsTabGeneral")?.classList.toggle("active", !isGuide);
  $("settingsTabGuide")?.classList.toggle("active", isGuide);
  $("settingsPanelGeneral")?.classList.toggle("hidden", isGuide);
  $("settingsPanelGuide")?.classList.toggle("hidden", !isGuide);
}

function applySettingsStatusBadges(s) {
  const st = s.mtga_status || {};
  const mtgaBadge = $("setupMtgaBadge");
  if (mtgaBadge) {
    if (st.game_dir_found && st.detailed_logs_enabled === true) {
      mtgaBadge.className = "badge badge-win";
      mtgaBadge.textContent = "✓ Hazır";
    } else if (st.game_dir_found && st.detailed_logs_enabled === false) {
      mtgaBadge.className = "badge badge-loss";
      mtgaBadge.textContent = "⚠ Detailed Logs Kapalı";
    } else if (st.game_dir_found) {
      mtgaBadge.className = "badge badge-warn";
      mtgaBadge.textContent = "Log bekleniyor";
    } else {
      mtgaBadge.className = "badge badge-loss";
      mtgaBadge.textContent = "⚠ Bulunamadı";
    }
  }
  const apiBadge = $("setupApiBadge");
  if (apiBadge) {
    if (s.has_api_key) {
      apiBadge.className = "badge badge-win";
      apiBadge.textContent = `✓ Bağlı (${s.api_key_masked})`;
    } else {
      apiBadge.className = "badge badge-loss";
      apiBadge.textContent = "⚠ Eksik";
    }
  }
  const asstBadge = $("setupAssistantBadge");
  if (asstBadge) {
    if (st.aetherhub_found) {
      asstBadge.className = "badge badge-win";
      asstBadge.textContent = "✓ Algılandı";
    } else {
      asstBadge.className = "badge badge-neutral";
      asstBadge.textContent = "Opsiyonel";
    }
  }
  const mtgaDet = $("mtgaDirDetected");
  if (mtgaDet) {
    mtgaDet.textContent = st.game_dir
      ? `Algılanan: ${st.game_dir}`
      : "Otomatik bulunamadı — Klasör Seç ile gösterebilirsin.";
  }
  const owDet = $("overwolfDirDetected");
  if (owDet) {
    owDet.textContent = st.overwolf_idb_dir
      ? `Algılanan önbellek: ${st.overwolf_idb_dir}`
      : "Overwolf / AetherHub önbelleği bulunamadı (opsiyonel).";
  }
}

async function openSettingsModal(initialTab = "general") {
  try {
    const s = await api("/api/settings");
    applySettingsStatusBadges(s);
    $("apiKeyInput").value = "";
    $("apiKeyStatus").textContent = s.has_api_key
      ? `Mevcut anahtar: ${s.api_key_masked} (değiştirmek istemiyorsan boş bırak)`
      : "Henüz API anahtarı girilmemiş.";
    const buildOptions = (selected) =>
      (s.available_models || [])
        .map(
          (m) =>
            `<option value="${escapeHtml(m.id)}" ${m.id === selected ? "selected" : ""}>${escapeHtml(
              m.label
            )}</option>`
        )
        .join("");
    $("matchModelSelect").innerHTML = buildOptions(s.gemini_match_model);
    $("strategyModelSelect").innerHTML = buildOptions(s.gemini_strategy_model);
    $("minMatchesInput").value = s.min_matches_for_rec ?? 5;
    $("mtgaDirInput").value = s.mtga_dir || "";
    if ($("overwolfDirInput")) $("overwolfDirInput").value = s.overwolf_dir || "";
    setSettingsTab(typeof initialTab === "string" ? initialTab : "general");
    $("settingsModal").classList.remove("hidden");
  } catch (err) {
    showToast(`Ayarlar yüklenemedi: ${err.message}`);
  }
}

$("settingsBtn").addEventListener("click", () => openSettingsModal("general"));
$("settingsTabGeneral")?.addEventListener("click", () => setSettingsTab("general"));
$("settingsTabGuide")?.addEventListener("click", () => setSettingsTab("guide"));

$("settingsForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/settings", {
      method: "POST",
      body: JSON.stringify({
        gemini_api_key: $("apiKeyInput").value || null,
        gemini_match_model: $("matchModelSelect").value,
        gemini_strategy_model: $("strategyModelSelect").value,
        min_matches_for_rec: Number($("minMatchesInput").value || 5),
        mtga_dir: $("mtgaDirInput").value,
        overwolf_dir: $("overwolfDirInput") ? $("overwolfDirInput").value : null,
      }),
    });
    $("settingsModal").classList.add("hidden");
    await loadSummaryAndMatches();
    showToast("Ayarlar kaydedildi.");
  } catch (err) {
    showToast(`Kaydedilemedi: ${err.message}`);
  }
});

// --- Faz 2: Deste & Kart Önerisi + Meta Karşılaştırma ---

function wcCostSummary(wc) {
  if (!wc) return "0 Wildcard";
  const parts = [];
  if (wc.mythic) parts.push(`${wc.mythic}M`);
  if (wc.rare) parts.push(`${wc.rare}R`);
  if (wc.uncommon) parts.push(`${wc.uncommon}U`);
  if (wc.common) parts.push(`${wc.common}C`);
  return parts.length ? parts.join(" ") : "0 Wildcard";
}

function renderInventoryBar(inv) {
  const wc = inv.wildcards || {};
  const srcNote =
    inv.collection_source === "cached" || inv.collection_source === "workspace_backup"
      ? " (yedek önbellek)"
      : "";
  let collText = "";
  if (inv.collection_source === "played_decks_only" || inv.collection_error) {
    const label =
      inv.collection_source === "played_decks_only"
        ? `Oynanan desteler (${(inv.unique_owned || 0).toLocaleString("tr-TR")} kart) • Tam koleksiyon?`
        : "Tam koleksiyon bağlı değil (Kurulum Rehberi)";
    collText = `<button type="button" class="badge badge-blue inv-setup-link" style="cursor:pointer;border:none">${escapeHtml(label)}</button>`;
  } else {
    collText = `<span class="muted">Koleksiyon: <strong>${(inv.unique_owned || 0).toLocaleString("tr-TR")}</strong> kart${srcNote}</span>`;
  }
  $("wcBadges").innerHTML = `
    <span class="wc-pill wc-m">${wc.mythic ?? 0}M</span>
    <span class="wc-pill wc-r">${wc.rare ?? 0}R</span>
    <span class="wc-pill wc-u">${wc.uncommon ?? 0}U</span>
    <span class="wc-pill wc-c">${wc.common ?? 0}C</span>
    ${collText}
  `;
  $("wcBadges").querySelector(".inv-setup-link")?.addEventListener("click", () => {
    $("deckAdvisorModal").classList.add("hidden");
    openSettingsModal("guide");
  });
}

async function loadInventory(force = false, preselectTarget = "") {
  const inv = await api(`/api/inventory${force ? "?force=true" : ""}`);
  renderInventoryBar(inv);
  const sel = $("advisorDeckSelect");
  const refSel = $("compareRefDeckSelect");
  const prev =
    preselectTarget ||
    sel.value ||
    (state.currentMatch?.deck_name ? `deck:${state.currentMatch.deck_name}` : "");

  let html = "";
  const families = state.families || [];
  if (families.length) {
    html += '<optgroup label="Oynanan Desteler">';
    for (const f of families) {
      if (f.family === "Bilinmeyen Deste") continue;
      if ((f.versions || []).length > 1) {
        html += `<option value="family:${escapeHtml(f.family)}">${escapeHtml(
          f.family
        )} — Tüm Sürümler (${f.total} maç • ${f.wins}G/${f.losses}M)</option>`;
      }
      for (const v of f.versions || []) {
        const prefix = (f.versions || []).length > 1 ? "↳ " : "";
        html += `<option value="deck:${escapeHtml(v.name)}">${prefix}${escapeHtml(v.name)} (${v.wins}G/${v.losses}M)</option>`;
      }
    }
    html += "</optgroup>";
  }

  const arena = (inv.decks || []).filter((d) => d.source !== "played");
  if (arena.length) {
    html += '<optgroup label="Diğer MTGA Destelerin">';
    for (const d of arena) {
      html += `<option value="deck:${escapeHtml(d.name)}">${escapeHtml(d.name)}</option>`;
    }
    html += "</optgroup>";
  }
  const optsHtml = html || '<option value="">Deste bulunamadı</option>';
  sel.innerHTML = optsHtml;
  if (refSel) {
    refSel.innerHTML = `<option value="">Referans yok (yalnızca wildcard maliyeti)</option>${html}`;
  }
  if (prev) {
    const normalized = prev.startsWith("family:") || prev.startsWith("deck:") ? prev : `deck:${prev}`;
    if (Array.from(sel.options).some((o) => o.value === normalized)) {
      sel.value = normalized;
    }
    if (refSel) {
      const { concrete_deck } = parseAdvisorSelection(normalized);
      const refVal = concrete_deck ? `deck:${concrete_deck}` : normalized;
      if (Array.from(refSel.options).some((o) => o.value === refVal)) {
        refSel.value = refVal;
      }
    }
  }
  updatePipelineHint();
  return inv;
}

function updatePipelineHint() {
  const selVal = $("advisorDeckSelect").value;
  const limit = Number($("advisorLimitSelect").value || 10);
  const { deck_name, deck_family, concrete_deck } = parseAdvisorSelection(selVal);
  const matched = (state.matches || [])
    .filter((m) => (deck_family ? (m.deck_family || m.deck_name) === deck_family : m.deck_name === deck_name))
    .slice(0, limit);
  const versionCount = concrete_deck
    ? (state.matches || []).filter((m) => m.deck_name === concrete_deck).length
    : 0;
  const minM = state.minMatchesForRec ?? 5;
  const recLocked = minM > 0 && versionCount < minM;
  const recLockNote = recLocked
    ? ` (Kart önerisi sınırı: ${versionCount}/${minM} maç — yeni kart önerisi atlanacak.)`
    : "";
  const unanalyzed = matched.filter((m) => !m.has_analysis).length;
  const el = $("pipelineHint");
  if (!matched.length) {
    el.textContent = "ℹ Bu deste için henüz maç kaydı yok — yalnızca deste listesi ve koleksiyon üzerinden kart önerisi üretilecek." + recLockNote;
  } else if (unanalyzed > 0) {
    el.textContent = `ℹ Son ${matched.length} maçın ${unanalyzed} tanesi henüz incelenmedi. "Tam Raporu Çalıştır" arka planda önce bu ${unanalyzed} maçı tek tek analiz eder, ardından Koçluk Özeti${recLocked ? "ni" : " ve 3 Kademeli Kart Önerisini"} üretir.${recLockNote}`;
  } else {
    el.textContent = `✓ Son ${matched.length} maçın tamamı zaten analizli — doğrudan Koçluk Özeti${recLocked ? "" : " ve 3 Kademeli Kart Önerisi"} üretilecek.${recLockNote}`;
  }
  refreshReportEstimate();
}

let _estSeq = 0;
async function refreshReportEstimate(ecoOverride = null) {
  const box = $("reportEstimateBox");
  if (!box) return;
  const selVal = $("advisorDeckSelect")?.value || "";
  if (!selVal) {
    box.classList.add("hidden");
    return;
  }
  if (typeof ecoOverride === "boolean") state._ecoMatchesOverride = ecoOverride;
  const useEco = state._ecoMatchesOverride === true;
  const { deck_name, deck_family } = parseAdvisorSelection(selVal);
  const formatName = $("advisorFormatSelect")?.value || "Standard";
  const limit = Number($("advisorLimitSelect")?.value || 10);
  const seq = ++_estSeq;
  try {
    const est = await api("/api/reports/estimate", {
      method: "POST",
      body: JSON.stringify({
        deck_name,
        deck_family,
        format_name: formatName,
        limit,
        eco_matches: useEco,
      }),
    });
    if (seq !== _estSeq) return;
    const isChecked =
      state._ecoMatchesOverride !== null
        ? state._ecoMatchesOverride
        : Boolean(est.recommend_eco_matches);
    const warnHtml = est.rpd_warning
      ? `<div class="report-estimate-warn">⚡ ${escapeHtml(est.rpd_warning)}</div>`
      : "";
    const ecoToggleHtml =
      est.recommend_eco_matches || state._ecoMatchesOverride !== null
        ? `<label class="eco-toggle">
             <input type="checkbox" id="reportEcoMatchesChk" ${isChecked ? "checked" : ""} />
             Tekli maçları yüksek kotalı Flash-Lite ile tara (${escapeHtml(est.eco_estimated_text)} • günlük kotayı korur)
           </label>`
        : "";
    const pacingNote =
      est.unanalyzed_count > 1
        ? `Free API hız koruması: maçlar arası ${est.rpm_gap_match} sn`
        : "Arka planda çalışır — uygulamayı kullanmaya devam edebilirsin";
    box.innerHTML = `
      <div class="report-estimate-head">
        <span><strong>⏱ Tahmini süre: ${escapeHtml(est.estimated_text)}</strong> • ${est.total_steps} adım</span>
        <span class="badge badge-neutral">${escapeHtml(pacingNote)}</span>
      </div>
      ${warnHtml}
      ${ecoToggleHtml}
    `;
    box.classList.remove("hidden");
    box.querySelector("#reportEcoMatchesChk")?.addEventListener("change", (e) => {
      refreshReportEstimate(e.currentTarget.checked);
    });
  } catch {
    if (seq === _estSeq) box.classList.add("hidden");
  }
}

function bindForceRecButton(container, deckName) {
  const btn = container.querySelector(".force-rec-btn");
  if (!btn) return;
  btn.addEventListener("click", async () => {
    if (!state.hasApiKey) {
      openSettingsModal();
      showToast("Önce Gemini API anahtarını gir.");
      return;
    }
    const origText = btn.textContent;
    btn.disabled = true;
    btn.textContent = "⏳ Kart önerisi üretiliyor...";
    try {
      const formatName = $("advisorFormatSelect")?.value || "Standard";
      const created = await api("/api/decks/recommendations", {
        method: "POST",
        body: JSON.stringify({ deck_name: deckName, format_name: formatName }),
      });
      renderDeckRecommendation(created, deckName);
      showToast(`${deckName} için kart önerisi hazır!`);
    } catch (err) {
      btn.disabled = false;
      btn.textContent = origText;
      showToast(`Kart önerisi hatası: ${err.message}`, 5000);
    }
  });
}

function renderRecVersionBarHtml(deckName, familyVersions) {
  if (!Array.isArray(familyVersions) || familyVersions.length <= 1) return "";
  const pills = familyVersions
    .map((v) => {
      const label = v.is_base ? "Ana Deste" : v.version;
      const isAct = v.name === deckName;
      const star = v.has_rec ? " ✦" : "";
      const games = `${v.total}m`;
      const title = v.has_rec
        ? `${v.name} — kayıtlı öneri var (${v.wins}G/${v.losses}M)`
        : `${v.name} — henüz kendi önerisi yok (${v.wins}G/${v.losses}M)`;
      return `<button type="button" class="rec-ver-pill ${isAct ? "active" : ""} ${v.has_rec ? "has-rec" : ""}" data-rec-ver="${escapeHtml(
        v.name
      )}" title="${escapeHtml(title)}">${escapeHtml(label)} <span class="rec-ver-meta">(${games}${star})</span></button>`;
    })
    .join("");
  return `<div class="rec-version-bar"><span class="rec-ver-label">Öneri Sürümü:</span>${pills}</div>`;
}

function bindRecVersionBar(container) {
  container.querySelectorAll("[data-rec-ver]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.recVer;
      if (!target) return;
      state.selectedRecDeck = target;
      loadLatestDeckRec(target);
    });
  });
  container.querySelectorAll("[data-jump-subdeck]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetName = btn.dataset.jumpSubdeck;
      const cardsTabBtn = document.querySelector('#ovTabs .tab[data-ovtab="cards"]');
      if (cardsTabBtn) cardsTabBtn.click();
      setTimeout(() => {
        const box = Array.from(document.querySelectorAll("#ovCardsContent .mtga-deck-box")).find(
          (b) => b.dataset.boxName === targetName
        );
        if (box) {
          box.click();
          box.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
      }, 40);
    });
  });
}

function renderDeckRecommendationInto(el, rec, deckName, familyMatches = null, familyVersions = null) {
  const vers = Array.isArray(familyVersions) ? familyVersions : state.recFamilyVersions || [];
  const versionCount = deckName
    ? (state.matches || []).filter((m) => m.deck_name === deckName).length
    : 0;
  const minM = state.minMatchesForRec ?? 5;
  const verBarHtml = renderRecVersionBarHtml(deckName, vers);
  const curVerObj = vers.find((v) => v.name === deckName);
  const verLabel = curVerObj ? (curVerObj.is_base ? "Ana Deste" : curVerObj.version) : deckName;

  if (!rec) {
    const otherWithRec = vers
      .filter((v) => v.name !== deckName && v.has_rec)
      .sort((a, b) => (b.rec_created_at || "").localeCompare(a.rec_created_at || ""))[0];
    const jumpOtherBtn = otherWithRec
      ? `<button type="button" class="btn btn-secondary btn-xs" data-rec-ver="${escapeHtml(
          otherWithRec.name
        )}">👁 ${escapeHtml(otherWithRec.is_base ? "Ana Deste" : otherWithRec.version)} Önerisini Gör</button>`
      : "";

    if (deckName && minM > 0 && versionCount < minM) {
      el.innerHTML = `${verBarHtml}<div class="coach-placeholder">
        <div>🧪 <strong>${escapeHtml(verLabel)}</strong> sürümü şu an test aşamasında (<strong>${versionCount}/${minM} maç</strong>). Ana deste ve önceki sürümlerin önerilerini karıştırmamak için bu sürümün kendi önerisi ${minM} maçta üretilir.</div>
        <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap;justify-content:center">
          ${jumpOtherBtn}
          <button type="button" class="btn btn-gold btn-xs force-rec-btn">✦ Sınırı Aşıp ${escapeHtml(verLabel)} İçin Üret</button>
        </div>
      </div>`;
      bindRecVersionBar(el);
      bindForceRecButton(el, deckName);
      return;
    }
    el.innerHTML = `${verBarHtml}<div class="coach-placeholder">
      <div><strong>${escapeHtml(deckName || "Seçili deste")}</strong> için henüz kendi kart önerisi üretilmedi. <strong>✦ Tam Raporu Çalıştır</strong> butonuna bas.</div>
      ${jumpOtherBtn ? `<div style="margin-top:10px">${jumpOtherBtn}</div>` : ""}
    </div>`;
    bindRecVersionBar(el);
    return;
  }

  let staleRecBanner = "";
  const prevTotal = rec.match_record?.total ?? 0;
  const isDiffVersion = Boolean(deckName && rec.deck_name && rec.deck_name !== deckName);
  const isStale = isDiffVersion || versionCount > prevTotal;
  if (isStale) {
    if (minM > 0 && versionCount < minM) {
      staleRecBanner = `<div class="warn-banner" style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
        <span>🔒 <strong>Önceki sürümün önerisi gösteriliyor:</strong> <strong>${escapeHtml(
          rec.deck_name
        )}</strong> (${prevTotal} maç). Yeni sürüm <strong>${escapeHtml(
          deckName
        )}</strong> henüz <strong>${versionCount}/${minM} maç</strong> olduğu için <strong>Tam Rapor</strong> kart önerisini bilerek atladı.</span>
        <button class="btn btn-gold btn-xs force-rec-btn">✦ Sınırı Aşıp Şimdi Güncelle</button>
      </div>`;
    } else {
      staleRecBanner = `<div class="warn-banner">⚠ <strong>Eski öneri:</strong> Bu kart önerisi <strong>${escapeHtml(
        rec.deck_name
      )}</strong> (${prevTotal} maç) için üretildi; şu an bu sürümde <strong>${versionCount} maç</strong> var. Yeni sürüme göre güncellemek için <strong>✦ Tam Raporu Çalıştır</strong>'a bas.</div>`;
    }
  }
  const warnHtml =
    staleRecBanner + (rec.cache_warning ? `<div class="warn-banner">⚠ ${escapeHtml(rec.cache_warning)}</div>` : "");
  const recCardNames = [];
  for (const t of rec.tiers || []) {
    for (const c of t.cuts || []) recCardNames.push(c.name);
    for (const a of t.adds || []) recCardNames.push(a.name);
    for (const m of t.missing || []) recCardNames.push(m.name);
  }
  registerCardNames(recCardNames, false);

  const tiersHtml = (rec.tiers || [])
    .map((t, idx) => {
      const cls = t.tier === "zero_wc" ? "tier-zero" : t.tier === "budget" ? "tier-budget" : "tier-full";
      const sub = t.existing_subdeck;
      const hasSubCls = sub ? "has-existing-subdeck" : "";
      let existingBannerHtml = "";
      if (sub) {
        const subWr = sub.winrate !== null && sub.winrate !== undefined ? `%${sub.winrate}` : "-";
        const bannerText =
          sub.status === "testing"
            ? `🧪 <span>Bu öneriyi içeren alt deste zaten mevcut: <strong>${escapeHtml(sub.name)}</strong> (${sub.wins}G/${sub.losses}M • ${subWr} • ${sub.total}/${sub.min_matches} maç) — <strong>Bu alt desteyi test etmeye devam et!</strong></span>`
            : sub.status === "not_played"
            ? `📦 <span>Bu öneri zaten kurulu: <strong>${escapeHtml(sub.name)}</strong> (0 maç) — Yeni kopya oluşturma, bu alt desteyle maç oyna!</span>`
            : `✓ <span>Bu öneri zaten test edildi: <strong>${escapeHtml(sub.name)}</strong> (${sub.wins}G/${sub.losses}M • ${subWr} • ${sub.total} maç)</span>`;
        existingBannerHtml = `<div class="tier-existing-banner status-${escapeHtml(sub.status)}">
          <div class="tier-existing-text">${bannerText}</div>
          <button type="button" class="btn btn-secondary btn-xs" data-jump-subdeck="${escapeHtml(sub.name)}">📜 Alt Desteyi Gör</button>
        </div>`;
      }

      const okBadge = t.affordable
        ? '<span class="badge badge-win">Bütçeye Uygun</span>'
        : '<span class="badge badge-loss">Yetersiz Wildcard</span>';
      const countBadge =
        t.total_cards === 60
          ? '<span class="badge badge-neutral">60 kart</span>'
          : `<span class="badge badge-warn">${t.total_cards} kart</span>`;

      const cutsHtml = (t.cuts || []).length
        ? (t.cuts || [])
            .map(
              (c) => `
                <div class="swap-item" data-card-preview="${escapeHtml(c.name)}">
                  <div class="swap-thumb-wrap is-loading"><img class="swap-thumb" src="${cardImgUrl(c.name)}" alt="${escapeHtml(c.name)}" loading="lazy" /></div>
                  <div class="swap-body">
                    <strong>-${c.qty} ${escapeHtml(c.name)}</strong>
                    <span class="swap-reason">${richText(c.reason)}</span>
                  </div>
                </div>`
            )
            .join("")
        : '<div class="muted">Çıkarılan kart yok.</div>';

      const addsHtml = (t.adds || []).length
        ? (t.adds || [])
            .map(
              (a) => `
                <div class="swap-item" data-card-preview="${escapeHtml(a.name)}">
                  <div class="swap-thumb-wrap is-loading"><img class="swap-thumb" src="${cardImgUrl(a.name)}" alt="${escapeHtml(a.name)}" loading="lazy" /></div>
                  <div class="swap-body">
                    <strong>+${a.qty} ${escapeHtml(a.name)}</strong>
                    <span class="swap-reason">${richText(a.reason)}</span>
                  </div>
                </div>`
            )
            .join("")
        : '<div class="muted">Eklenen kart yok.</div>';

      const missingHtml = (t.missing || []).length
        ? `<div class="missing-list"><strong>Eksik kartlar:</strong> ${(t.missing || [])
            .map(
              (m) =>
                `<span class="card-ref" data-card-preview="${escapeHtml(m.name)}">${escapeHtml(
                  m.name
                )}</span> (${m.missing} eksik, elde ${m.owned}/${m.required}, ${escapeHtml(m.rarity)})`
            )
            .join(" • ")}</div>`
        : "";

      const wrBadge = t.estimated_winrate_delta
        ? `<span class="badge badge-blue" title="${escapeHtml(t.winrate_rationale || "AI tahmini etki")}">📈 Tahmini WR: ${escapeHtml(
            t.estimated_winrate_delta
          )}</span>`
        : "";
      const legalBadge =
        t.illegal_cards && t.illegal_cards.length
          ? `<span class="badge badge-loss" title="Format dışı kartlar: ${escapeHtml(
              t.illegal_cards.join(", ")
            )}">⚠ Format Dışı: ${escapeHtml(t.illegal_cards.join(", "))}</span>`
          : t.format_legal === true
          ? `<span class="badge badge-win">✓ ${escapeHtml(rec.format_name || "Format")} Yasal</span>`
          : "";
      const wrNote = t.winrate_rationale
        ? `<div class="muted" style="font-size:0.8rem">📈 <strong>Etki tahmini:</strong> ${richText(t.winrate_rationale)} <em>(AI tahmini — gerçek ölçüm için yeni listeyle maç oyna)</em></div>`
        : "";
      const copyBtnLabel = sub ? "📋 Yine de Kopyala" : "📋 Arena Import Kopyala";

      return `
        <div class="tier-card ${cls} ${hasSubCls}">
          ${existingBannerHtml}
          <div class="tier-head">
            <div>
              <div class="tier-title">${escapeHtml(t.title)}</div>
              <div class="muted" style="margin-top:2px">${richText(t.summary)}</div>
            </div>
            <div class="tier-badges">
              ${legalBadge}
              ${wrBadge}
              ${countBadge}
              <span class="badge badge-gold">${escapeHtml(wcCostSummary(t.wildcard_cost))}</span>
              ${okBadge}
              <button class="btn btn-secondary btn-xs copy-import-btn" data-tier-idx="${idx}">${copyBtnLabel}</button>
            </div>
          </div>
          ${wrNote}
          <div class="swap-grid">
            <div class="swap-box cuts"><h5>Çıkarılacaklar</h5>${cutsHtml}</div>
            <div class="swap-box adds"><h5>Eklenecekler</h5>${addsHtml}</div>
          </div>
          ${missingHtml}
        </div>
      `;
    })
    .join("");

  const recVerObj = vers.find((v) => v.name === rec.deck_name);
  const recVerLbl = recVerObj ? (recVerObj.is_base ? "Ana Deste" : recVerObj.version) : rec.deck_name;
  const fbRecBadge = renderFallbackModelBadge(rec.model, state.strategyModel);
  el.innerHTML = `
    ${verBarHtml}
    ${warnHtml}
    <div class="verdict-card">
      <div class="card-kicker" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
        <span class="badge ${recVerObj?.is_base ? "badge-gold" : "badge-blue"}">🎯 Hedef Sürüm: ${escapeHtml(recVerLbl)}</span>
        DESTE TEŞHİSİ (${escapeHtml(rec.deck_name)} • ${escapeHtml(rec.format_name || "Standard")} • ${escapeHtml(rec.model)}) ${fbRecBadge}
      </div>
      <div class="muted" style="font-size:0.78rem;margin:4px 0 6px">Aşağıdaki çıkarma/ekleme önerileri yalnızca <strong>${escapeHtml(rec.deck_name)}</strong> kart listesi içindir.</div>
      <p>${richText(rec.diagnosis)}</p>
    </div>
    ${tiersHtml}
  `;

  bindRecVersionBar(el);
  bindForceRecButton(el, deckName);

  el.querySelectorAll(".copy-import-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const t = (rec.tiers || [])[Number(btn.dataset.tierIdx)];
      if (!t?.arena_export) return;
      let text = t.arena_export;
      if (!text.startsWith("About\n")) {
        const suffix =
          t.tier === "zero_wc" ? "AI_0WC" : t.tier === "budget" ? "AI_Ekonomik" : t.tier === "full_meta" ? "AI_Meta" : "AI";
        const exportName = t.export_name || `${rec.deck_name || "Deck"}_${suffix}`;
        text = `About\nName ${exportName}\n\n${text}`;
      }
      const ok = await copyTextSafe(text);
      showToast(ok ? "Deste adı dahil 60 kartlık MTGA Import listesi kopyalandı!" : "Panoya kopyalanamadı.");
    });
  });
}

function renderDeckRecommendation(rec, deckName) {
  if (state.selectedDeckFamily && $("ovRecsContent")) {
    renderDeckRecommendationInto($("ovRecsContent"), rec, deckName, null, state.recFamilyVersions);
  }
}

async function loadLatestDeckRec(deckName) {
  if (!deckName) {
    renderDeckRecommendation(null, "");
    return;
  }
  try {
    const res = await api(`/api/decks/recommendations/latest?deck_name=${encodeURIComponent(deckName)}&strict=true`);
    if (Array.isArray(res.family_versions)) {
      state.recFamilyVersions = res.family_versions;
    }
    renderDeckRecommendation(res.recommendation, deckName);
  } catch {
    renderDeckRecommendation(null, deckName);
  }
}

async function loadAdvisorPanels(selVal) {
  updatePipelineHint();
  if (state.selectedDeckFamily) {
    const { concrete_deck } = parseAdvisorSelection(selVal);
    await Promise.all([loadCrossInsightForSelection(selVal), loadLatestDeckRec(concrete_deck)]);
  }
}

function setAdvisorModalMode(mode) {
  const isCompare = mode === "compare";
  $("advisorReportSection")?.classList.toggle("hidden", isCompare);
  $("advisorCompareSection")?.classList.toggle("hidden", !isCompare);
  if ($("advisorModalTitle")) {
    $("advisorModalTitle").textContent = isCompare ? "⚖ Meta Deste Karşılaştır" : "✦ Tam Deste Raporu";
  }
}

async function openDeckAdvisorModal(preselectTarget = "", autoRun = false, mode = "report") {
  $("deckAdvisorModal").classList.remove("hidden");
  setAdvisorModalMode(mode);
  try {
    state._ecoMatchesOverride = null;
    await loadInventory(false, preselectTarget);
    if (mode !== "compare") {
      updatePipelineHint();
      if (state.activeReportJob) renderReportJob(state.activeReportJob, { fromSummary: true });
      if (autoRun) {
        $("runFullReportBtn").click();
      }
    }
  } catch (err) {
    showToast(`Envanter yüklenemedi: ${err.message}`, 4500);
  }
}

$("emptyCompareBtn")?.addEventListener("click", () => openDeckAdvisorModal("", false, "compare"));

$("refreshInvBtn").addEventListener("click", async () => {
  $("refreshInvBtn").disabled = true;
  try {
    await loadInventory(true);
    showToast("Koleksiyon ve wildcard bütçesi yenilendi.");
  } catch (err) {
    showToast(err.message, 4000);
  } finally {
    $("refreshInvBtn").disabled = false;
  }
});

$("advisorDeckSelect").addEventListener("change", () => {
  updatePipelineHint();
});

$("advisorLimitSelect").addEventListener("change", () => {
  updatePipelineHint();
});

let _pipelineAbort = null;

function appendPipelineLog(msg, cls = "") {
  const div = document.createElement("div");
  if (cls) div.className = cls;
  div.textContent = msg;
  const logEl = $("pipelineLog");
  logEl.appendChild(div);
  logEl.scrollTop = logEl.scrollHeight;
}

function updatePipelineBar(done, total, statusText) {
  const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
  $("pipelineBar").style.width = `${pct}%`;
  $("pipelinePct").textContent = `${pct}%`;
  if (statusText) $("pipelineStatusText").textContent = statusText;
}

function stopReportPolling() {
  if (state._reportPollTimer) {
    clearTimeout(state._reportPollTimer);
    state._reportPollTimer = null;
  }
}

function startReportPolling() {
  stopReportPolling();
  const tick = async () => {
    try {
      const res = await api("/api/reports/active");
      const job = res.job || null;
      if (job) {
        renderReportJob(job, { fromSummary: false });
        if (job.status === "running") {
          state._reportPollTimer = setTimeout(tick, 1500);
          return;
        }
      }
    } catch {
      state._reportPollTimer = setTimeout(tick, 3000);
      return;
    }
    stopReportPolling();
  };
  state._reportPollTimer = setTimeout(tick, 1200);
}

function renderReportJob(job, opts = {}) {
  const bar = $("reportTopBar");
  if (!bar) return;
  if (!job) {
    bar.classList.add("hidden");
    state.activeReportJob = null;
    state._lastReportDoneSteps = -1;
    state._lastReportStatus = null;
    return;
  }
  const prevStatus = state._lastReportStatus;
  const prevDone = state._lastReportDoneSteps;
  state.activeReportJob = job;
  state._lastReportStatus = job.status;
  state._lastReportDoneSteps = job.done_steps ?? 0;

  const isRunning = job.status === "running";
  const isDone = job.status === "done";
  const isErr = job.status === "error";
  const isCancel = job.status === "cancelled";

  bar.classList.remove("hidden", "is-done", "is-error", "is-cancelled");
  if (isDone) bar.classList.add("is-done");
  else if (isErr) bar.classList.add("is-error");
  else if (isCancel) bar.classList.add("is-cancelled");

  $("reportTopSpinner")?.classList.toggle("hidden", !isRunning);
  if ($("reportTopTitle")) {
    $("reportTopTitle").textContent = isRunning
      ? `Arka planda rapor: ${job.deck_label || ""}`
      : isDone
      ? `Rapor hazır: ${job.deck_label || ""}`
      : isErr
      ? `Rapor hatası: ${job.deck_label || ""}`
      : `Rapor durduruldu: ${job.deck_label || ""}`;
  }
  if ($("reportTopStepBadge")) {
    $("reportTopStepBadge").textContent = `${job.done_steps ?? 0}/${job.total_steps ?? 0} (%${job.pct ?? 0})`;
  }
  if ($("reportTopMsg")) $("reportTopMsg").textContent = job.message || "";
  if ($("reportTopEta")) {
    $("reportTopEta").textContent = isRunning && job.eta_text ? `• Kalan ${job.eta_text}` : "";
  }
  if ($("reportTopFill")) $("reportTopFill").style.width = `${job.pct ?? 0}%`;
  $("reportTopStopBtn")?.classList.toggle("hidden", !isRunning);
  $("reportTopOpenDeckBtn")?.classList.toggle("hidden", !isDone || !job.deck_family);
  $("reportTopDismissBtn")?.classList.toggle("hidden", isRunning);

  // Modal aciksa loglari ve ilerlemeyi senkronize et
  if ($("runFullReportBtn")) $("runFullReportBtn").disabled = isRunning;
  $("stopFullReportBtn")?.classList.toggle("hidden", !isRunning);
  const prog = $("pipelineProgress");
  if (prog) {
    prog.classList.remove("hidden");
    $("pipelineSpinner")?.classList.toggle("hidden", !isRunning);
    updatePipelineBar(job.done_steps ?? 0, job.total_steps ?? 1, job.message || "");
    const logEl = $("pipelineLog");
    if (logEl) {
      logEl.innerHTML = "";
      (job.logs || []).forEach((entry) => {
        const div = document.createElement("div");
        if (entry.level) div.className = entry.level;
        div.textContent = entry.message || "";
        logEl.appendChild(div);
      });
      logEl.scrollTop = logEl.scrollHeight;
    }
  }

  // Adim tamamlandikca sol panel & kota rozetini canli tazele (sohbeti asla sifirlama)
  if (!opts.fromSummary && isRunning && job.done_steps > prevDone && prevDone >= 0) {
    loadSummaryAndMatches().catch(() => {});
  }

  // Tamamlanma gecisi
  if (!opts.fromSummary && prevStatus === "running" && !isRunning) {
    loadSummaryAndMatches().catch(() => {});
    if (isDone) {
      showToast(
        job.rec_skipped_msg
          ? `Koçluk özeti hazır (${job.rec_skipped_msg})`
          : "Arka plandaki tam deste raporu hazır!",
        job.rec_skipped_msg ? 5500 : 4000
      );
      if (state.selectedDeckFamily && state.selectedDeckFamily === job.deck_family) {
        selectDeckOverview(job.deck_family, job.sel_val || state.overviewCtx.crossTarget, job.concrete_deck || state.overviewCtx.concreteDeck);
      }
    } else if (isErr) {
      showToast(job.message || "Rapor hatası", 5500);
    } else if (isCancel) {
      showToast("Rapor durduruldu (biten analizler kaydedildi).", 4000);
    }
  }
}

async function cancelActiveReportJob() {
  try {
    const res = await api("/api/reports/cancel", { method: "POST" });
    if (res.job) renderReportJob(res.job, { fromSummary: true });
  } catch (err) {
    showToast(`Durdurulamadı: ${err.message}`);
  }
}

$("stopFullReportBtn").addEventListener("click", cancelActiveReportJob);
$("reportTopStopBtn")?.addEventListener("click", cancelActiveReportJob);
$("reportTopDetailBtn")?.addEventListener("click", () => {
  const pre = state.activeReportJob?.sel_val || "";
  openDeckAdvisorModal(pre, false, "report");
});
$("reportTopOpenDeckBtn")?.addEventListener("click", async () => {
  const job = state.activeReportJob;
  if (job?.deck_family) {
    await selectDeckOverview(job.deck_family, job.sel_val || `family:${job.deck_family}`, job.concrete_deck || job.deck_family);
  }
  await api("/api/reports/dismiss", { method: "POST" }).catch(() => {});
  renderReportJob(null);
});
$("reportTopDismissBtn")?.addEventListener("click", async () => {
  await api("/api/reports/dismiss", { method: "POST" }).catch(() => {});
  renderReportJob(null);
});

$("runFullReportBtn").addEventListener("click", async () => {
  if (!state.hasApiKey) {
    $("deckAdvisorModal").classList.add("hidden");
    openSettingsModal("guide");
    showToast("Önce Gemini API anahtarını gir.");
    return;
  }
  const selVal = $("advisorDeckSelect").value;
  if (!selVal) return;
  const { deck_name, deck_family, concrete_deck } = parseAdvisorSelection(selVal);
  const formatName = $("advisorFormatSelect").value;
  const limit = Number($("advisorLimitSelect").value || 10);
  const ecoChk = $("reportEcoMatchesChk");
  const ecoMatches = Boolean(ecoChk && ecoChk.checked);

  $("runFullReportBtn").disabled = true;
  try {
    const res = await api("/api/reports/start", {
      method: "POST",
      body: JSON.stringify({
        deck_name,
        deck_family,
        format_name: formatName,
        limit,
        eco_matches: ecoMatches,
        sel_val: selVal,
      }),
    });
    if (res.job) {
      state._lastReportDoneSteps = 0;
      state._lastReportStatus = "running";
      renderReportJob(res.job, { fromSummary: true });
      startReportPolling();
      $("deckAdvisorModal").classList.add("hidden");
      showToast(
        `Rapor arka planda başlatıldı (${res.job.eta_text || "hazırlanıyor"}) — uygulamayı kullanmaya devam edebilirsin.`,
        4500
      );
    }
  } catch (err) {
    $("runFullReportBtn").disabled = false;
    showToast(`Rapor başlatılamadı: ${err.message}`, 5000);
  }
});

$("runCompareBtn").addEventListener("click", async () => {
  const text = $("compareTextarea").value.trim();
  if (!text) {
    showToast("Karşılaştırmak için bir Arena deste listesi yapıştır.");
    return;
  }
  const refVal = $("compareRefDeckSelect")?.value || "";
  const { concrete_deck } = parseAdvisorSelection(refVal);
  const refDeck = refVal ? concrete_deck || null : null;
  $("runCompareBtn").disabled = true;
  try {
    const r = await api("/api/decks/compare", {
      method: "POST",
      body: JSON.stringify({ candidate_text: text, ref_deck_name: refDeck }),
    });
    const okBadge = r.affordable
      ? '<span class="badge badge-win">BÜTÇEYE UYGUN</span>'
      : '<span class="badge badge-loss">YETERSİZ WILDCARD</span>';
    const sharedText =
      r.shared_with_ref !== null && r.shared_with_ref !== undefined
        ? `<span class="badge badge-blue">Ortak: ${r.shared_with_ref}/${r.total_cards}</span>`
        : "";
    const warnHtml = r.cache_warning ? `<div class="warn-banner">⚠ ${escapeHtml(r.cache_warning)}</div>` : "";
    const missingHtml = (r.missing || []).length
      ? (r.missing || [])
          .map(
            (m) => `
              <div class="swap-item" data-card-preview="${escapeHtml(m.name)}">
                <div class="swap-thumb-wrap is-loading"><img class="swap-thumb" src="${cardImgUrl(m.name)}" alt="${escapeHtml(m.name)}" loading="lazy" /></div>
                <div class="swap-body">
                  <strong>${escapeHtml(m.name)}</strong>
                  <span class="swap-reason">${m.missing} eksik (elde ${m.owned}/${m.required}, ${escapeHtml(m.rarity)})</span>
                </div>
              </div>`
          )
          .join("")
      : '<div style="color:var(--green);font-weight:600">Eksik kart yok (0 Wildcard)!</div>';

    $("compareResult").innerHTML = `
      ${warnHtml}
      <div class="tier-card tier-budget">
        <div class="tier-head">
          <div class="tier-title">Karşılaştırma Sonucu (${r.total_cards} ana kart${r.sideboard_count ? ` + ${r.sideboard_count} SB` : ""})</div>
          <div class="tier-badges">
            ${sharedText}
            <span class="badge badge-gold">${escapeHtml(wcCostSummary(r.wildcard_cost))}</span>
            ${okBadge}
          </div>
        </div>
        <div class="missing-list">${missingHtml}</div>
      </div>
    `;
  } catch (err) {
    showToast(err.message, 5000);
  } finally {
    $("runCompareBtn").disabled = false;
  }
});

// --- Agentic Deste Sohbeti (Koçluk & Deste Kurma) ---

const CHAT_TOOL_LABELS = {
  list_deck_matches: "Maç Listesi",
  get_match_turn_details: "Tur Detayları",
  lookup_card: "Kart Sorgula",
  search_collection_cards: "Koleksiyon Ara",
  propose_deck_swap: "Deste Taslağı Doğrula",
};

function chatEls(scope) {
  const cap = scope === "coaching" ? "Coaching" : "Deckbuilder";
  return {
    badge: $(`chat${cap}VersionBadge`),
    messages: $(`chat${cap}Messages`),
    live: $(`chat${cap}Live`),
    form: $(`chat${cap}Form`),
    input: $(`chat${cap}Input`),
    sendBtn: $(`chat${cap}SendBtn`),
    stopBtn: $(`chat${cap}StopBtn`),
  };
}

function activeFormatValue() {
  return $("ovFormatSelect")?.value || $("advisorFormatSelect")?.value || "Standard";
}

function updateChatVersionBadges() {
  const { concreteDeck, family } = state.overviewCtx;
  const label = concreteDeck || family || "-";
  const fmt = activeFormatValue();
  const cBadge = chatEls("coaching").badge;
  const dBadge = chatEls("deckbuilder").badge;
  if (cBadge) cBadge.textContent = label;
  if (dBadge) dBadge.textContent = `${label} • ${fmt}`;
}

function formatChatText(raw) {
  let s = escapeHtml(raw || "");
  s = s.replace(/^#{1,4}\s+(.+)$/gm, '<div class="chat-heading">$1</div>');
  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/(^|[^*\w])\*([^*\n]+)\*(?!\w)/g, "$1<em>$2</em>");
  s = s.replace(/`([^`\n]+)`/g, "<code>$1</code>");
  return linkifyCardNames(s);
}

function renderToolTraceHtml(trace) {
  if (!trace || !trace.length) return "";
  const chips = trace
    .map((t) => {
      const lbl = CHAT_TOOL_LABELS[t.name] || t.name;
      const cls = t.ok === false ? "tool-chip err" : "tool-chip ok";
      const icon = t.ok === false ? "⚠" : "✓";
      return `<span class="${cls}" title="${escapeHtml(t.name)}">${icon} <strong>${escapeHtml(lbl)}:</strong> ${escapeHtml(t.summary || "")}</span>`;
    })
    .join("");
  return `
    <details class="tool-trace-details">
      <summary>🔧 ${trace.length} araç kullanıldı</summary>
      <div class="tool-trace-list">${chips}</div>
    </details>
  `;
}

function renderChatDraftHtml(draft, key) {
  if (!draft || !draft.valid) return "";
  state.chatDrafts.set(key, draft);
  const legalBadge = draft.legality_unknown
    ? `<span class="badge badge-warn">? Yasallık doğrulanamadı</span>`
    : draft.format_legal
    ? `<span class="badge badge-win">✓ ${escapeHtml(draft.format_name || "Format")} Yasal</span>`
    : `<span class="badge badge-loss">⚠ Format Dışı</span>`;
  const okBadge = draft.affordable
    ? '<span class="badge badge-win">Bütçeye Uygun</span>'
    : '<span class="badge badge-loss">Yetersiz WC</span>';
  const cutsHtml = (draft.cuts || [])
    .map(
      (c) => `
        <div class="swap-item" data-card-preview="${escapeHtml(c.name)}">
          <div class="swap-thumb-wrap is-loading"><img class="swap-thumb" src="${cardImgUrl(c.name)}" alt="${escapeHtml(c.name)}" loading="lazy" /></div>
          <div class="swap-body">
            <strong>-${c.qty} ${escapeHtml(c.name)}</strong>
            ${c.reason ? `<span class="swap-reason">${escapeHtml(c.reason)}</span>` : ""}
          </div>
        </div>`
    )
    .join("");
  const addsHtml = (draft.adds || [])
    .map(
      (a) => `
        <div class="swap-item" data-card-preview="${escapeHtml(a.name)}">
          <div class="swap-thumb-wrap is-loading"><img class="swap-thumb" src="${cardImgUrl(a.name)}" alt="${escapeHtml(a.name)}" loading="lazy" /></div>
          <div class="swap-body">
            <strong>+${a.qty} ${escapeHtml(a.name)}</strong>
            ${a.reason ? `<span class="swap-reason">${escapeHtml(a.reason)}</span>` : ""}
          </div>
        </div>`
    )
    .join("");
  const missingHtml = (draft.missing || []).length
    ? `<div class="missing-list"><strong>Eksik kartlar:</strong> ${(draft.missing || [])
        .map((m) => `${escapeHtml(m.name)} (${m.missing} eksik, elde ${m.owned}/${m.required}, ${escapeHtml(m.rarity)})`)
        .join(" • ")}</div>`
    : "";

  return `
    <div class="chat-draft-card">
      <div class="tier-head">
        <div>
          <div class="tier-title">✓ Doğrulanmış Taslak: ${escapeHtml(draft.export_name || "Yeni Sürüm")}</div>
          ${draft.reason_summary ? `<div class="muted" style="font-size:0.8rem;margin-top:2px">${escapeHtml(draft.reason_summary)}</div>` : ""}
        </div>
        <div class="tier-badges">
          ${legalBadge}
          <span class="badge badge-neutral">${draft.total_cards} kart</span>
          <span class="badge badge-gold">${escapeHtml(wcCostSummary(draft.wildcard_cost))}</span>
          ${okBadge}
          <button type="button" class="btn btn-gold btn-xs chat-apply-draft-btn" data-draft-key="${escapeHtml(key)}">✦ Üstteki Öneriye Kaydet</button>
          <button type="button" class="btn btn-secondary btn-xs chat-copy-draft-btn" data-draft-key="${escapeHtml(key)}">📋 Arena Import Kopyala</button>
        </div>
      </div>
      <div class="swap-grid">
        <div class="swap-box cuts"><h5>Çıkarılacaklar</h5>${cutsHtml || '<div class="muted">Yok</div>'}</div>
        <div class="swap-box adds"><h5>Eklenecekler</h5>${addsHtml || '<div class="muted">Yok</div>'}</div>
      </div>
      ${missingHtml}
    </div>
  `;
}

function renderChatMessageEl(msg, idxKey) {
  const div = document.createElement("div");
  div.className = `chat-bubble ${msg.role === "user" ? "user" : "assistant"}`;
  const rawContent = msg.content || "";
  if (msg.role === "user") {
    div.innerHTML = `
      <div class="chat-bubble-body">${escapeHtml(rawContent)}</div>
      <div class="chat-bubble-footer" style="justify-content:flex-end">
        <button type="button" class="btn btn-secondary btn-xs chat-copy-msg-btn" title="Mesajı kopyala">📋 Kopyala</button>
      </div>
    `;
  } else {
    const traceHtml = renderToolTraceHtml(msg.tool_trace);
    const draftHtml = msg.deck_draft ? renderChatDraftHtml(msg.deck_draft, idxKey) : "";
    const metaParts = [];
    if (msg.model) metaParts.push(msg.model);
    if (msg.created_at) metaParts.push(fmtDate(msg.created_at));
    div.innerHTML = `
      ${traceHtml}
      <div class="chat-bubble-body">${formatChatText(rawContent)}</div>
      ${draftHtml}
      <div class="chat-bubble-footer">
        <span class="chat-bubble-meta">${escapeHtml(metaParts.join(" • "))}</span>
        <button type="button" class="btn btn-secondary btn-xs chat-copy-msg-btn" title="Mesajı kopyala">📋 Kopyala</button>
      </div>
    `;
  }
  div.querySelector(".chat-copy-msg-btn")?.addEventListener("click", async () => {
    const ok = await copyTextSafe(rawContent);
    showToast(ok ? "Mesaj panoya kopyalandı!" : "Panoya kopyalanamadı.");
  });
  return div;
}

function bindChatCopyButtons(container) {
  container.querySelectorAll(".chat-copy-draft-btn").forEach((btn) => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = "1";
    btn.addEventListener("click", async () => {
      const draft = state.chatDrafts.get(btn.dataset.draftKey);
      if (!draft?.arena_export) return;
      const ok = await copyTextSafe(draft.arena_export);
      showToast(ok ? `${draft.export_name || "Taslak"} Arena Import listesi kopyalandı!` : "Panoya kopyalanamadı.");
    });
  });

  container.querySelectorAll(".chat-apply-draft-btn").forEach((btn) => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = "1";
    btn.addEventListener("click", async () => {
      const draft = state.chatDrafts.get(btn.dataset.draftKey);
      const { concreteDeck, family } = state.overviewCtx;
      const targetDeck = concreteDeck || draft?.base_deck || family;
      if (!draft || !targetDeck) return;
      const origTxt = btn.textContent;
      btn.disabled = true;
      btn.textContent = "⏳ Kaydediliyor...";
      try {
        const updatedRec = await api("/api/deck-chat/apply-draft", {
          method: "POST",
          body: JSON.stringify({
            deck_name: targetDeck,
            format_name: activeFormatValue(),
            draft,
          }),
        });
        renderDeckRecommendation(updatedRec, targetDeck);
        showToast("Taslak üstteki Kart Önerisi bölümüne eklendi!");
        $("ovRecsContent")?.scrollIntoView({ behavior: "smooth", block: "start" });
      } catch (err) {
        showToast(`Kaydedilemedi: ${err.message}`, 5000);
      } finally {
        btn.disabled = false;
        btn.textContent = origTxt;
      }
    });
  });
}

function renderDeckChatList(scope, messages) {
  const { messages: container } = chatEls(scope);
  if (!container) return;
  container.innerHTML = "";
  if (!messages || !messages.length) {
    const hint =
      scope === "coaching"
        ? "Bu desteyle ilgili maç hatalarını, tur detaylarını veya mana dengesini sorabilirsin."
        : "Koleksiyonuna ve formata uygun kart önerileri iste; AI her öneriyi araçlarla doğrular.";
    container.innerHTML = `<div class="chat-empty">${hint}</div>`;
    return;
  }
  messages.forEach((m, i) => {
    const key = `${scope}:${m.id ?? i}`;
    container.appendChild(renderChatMessageEl(m, key));
  });
  bindChatCopyButtons(container);
  container.scrollTop = container.scrollHeight;
}

async function loadDeckChat(family, scope, loadTok) {
  if (!family) return;
  try {
    const res = await api(
      `/api/deck-chat?deck_family=${encodeURIComponent(family)}&scope=${encodeURIComponent(scope)}&limit=50`
    );
    if (loadTok !== state.chatLoadToken || state.overviewCtx.family !== family) return;
    renderDeckChatList(scope, res.messages || []);
  } catch {
    if (loadTok !== state.chatLoadToken) return;
    renderDeckChatList(scope, []);
  }
}

function appendChatErrorWithRetry(scope, els, tempUserEl, message, errText, trace) {
  const errEl = document.createElement("div");
  errEl.className = "chat-bubble assistant is-error";
  const traceHtml = renderToolTraceHtml(trace);
  errEl.innerHTML = `
    ${traceHtml}
    <div class="chat-bubble-body">⚠ ${escapeHtml(errText || "Bilinmeyen bir hata oluştu.")}</div>
    <div class="chat-retry-bar">
      <button type="button" class="btn btn-gold btn-xs chat-retry-btn">↻ Tekrar Dene</button>
      <button type="button" class="btn btn-secondary btn-xs chat-edit-retry-btn">✎ Düzenle</button>
    </div>
  `;
  errEl.querySelector(".chat-retry-btn")?.addEventListener("click", () => {
    if (state.chatBusy[scope]) return;
    errEl.remove();
    tempUserEl?.remove();
    sendDeckChat(scope, message);
  });
  errEl.querySelector(".chat-edit-retry-btn")?.addEventListener("click", () => {
    if (state.chatBusy[scope]) return;
    errEl.remove();
    tempUserEl?.remove();
    if (els.input) {
      els.input.value = message;
      els.input.focus();
    }
  });
  els.messages.appendChild(errEl);
  els.messages.scrollTop = els.messages.scrollHeight;
  return errEl;
}

async function sendDeckChat(scope, textOverride = null) {
  const { family, concreteDeck } = state.overviewCtx;
  if (!family) return;
  if (state.chatBusy[scope]) return;
  if (!state.hasApiKey) {
    openSettingsModal();
    showToast("Önce Gemini API anahtarını gir.");
    return;
  }
  const els = chatEls(scope);
  const message = (textOverride !== null ? textOverride : els.input.value).trim();
  if (!message) return;

  const formatName = activeFormatValue();
  const streamTok = state.chatLoadToken;
  if (textOverride === null) els.input.value = "";

  // Bos durum mesajini kaldir ve kullanici balonunu aninda goster
  const emptyEl = els.messages.querySelector(".chat-empty");
  if (emptyEl) emptyEl.remove();
  const tempUserEl = renderChatMessageEl({ role: "user", content: message }, `tmp:${Date.now()}`);
  els.messages.appendChild(tempUserEl);
  els.messages.scrollTop = els.messages.scrollHeight;

  state.chatBusy[scope] = true;
  const ctrl = new AbortController();
  state.chatAbort[scope] = ctrl;
  els.sendBtn.disabled = true;
  els.stopBtn.classList.remove("hidden");
  els.live.classList.remove("hidden");
  els.live.innerHTML = `<div class="spinner" style="width:14px;height:14px;border-width:2px"></div><span>Düşünüyor...</span>`;

  const liveTrace = [];
  let savedDone = false;
  let gotError = false;

  try {
    const resp = await fetch("/api/deck-chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-App-Token": getAppToken() },
      body: JSON.stringify({
        deck_family: family,
        concrete_deck: concreteDeck || family,
        format_name: formatName,
        scope,
        message,
      }),
      signal: ctrl.signal,
    });
    if (!resp.ok || !resp.body) {
      throw new Error(`HTTP ${resp.status}`);
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop() || "";

      for (const chunk of parts) {
        const line = chunk.trim();
        if (!line.startsWith("data:")) continue;
        const ev = JSON.parse(line.slice(5).trim());

        if (ev.type === "tool_start") {
          if (state.overviewCtx.family !== family || state.chatLoadToken !== streamTok) continue;
          const lbl = CHAT_TOOL_LABELS[ev.name] || ev.name;
          els.live.innerHTML = `<div class="spinner" style="width:14px;height:14px;border-width:2px"></div><span>Araç çalışıyor: <strong>${escapeHtml(lbl)}</strong>...</span>`;
        } else if (ev.type === "tool_done") {
          liveTrace.push(ev);
          if (state.overviewCtx.family !== family || state.chatLoadToken !== streamTok) continue;
          const lbl = CHAT_TOOL_LABELS[ev.name] || ev.name;
          const icon = ev.ok === false ? "⚠" : "✓";
          els.live.innerHTML = `<div class="spinner" style="width:14px;height:14px;border-width:2px"></div><span>${icon} <strong>${escapeHtml(lbl)}:</strong> ${escapeHtml(ev.summary || "")}</span>`;
        } else if (ev.type === "done") {
          savedDone = true;
          const msgObj = ev.assistant_message || {
            role: "assistant",
            content: "",
            tool_trace: ev.tool_trace || liveTrace,
            deck_draft: ev.deck_draft,
            model: ev.model,
          };
          if (state.overviewCtx.family === family && state.chatLoadToken === streamTok) {
            const key = `${scope}:${msgObj.id ?? Date.now()}`;
            els.messages.appendChild(renderChatMessageEl(msgObj, key));
            bindChatCopyButtons(els.messages);
            els.messages.scrollTop = els.messages.scrollHeight;
          }
        } else if (ev.type === "error") {
          gotError = true;
          if (state.overviewCtx.family !== family || state.chatLoadToken !== streamTok) continue;
          showToast(ev.message, 5500);
          appendChatErrorWithRetry(scope, els, tempUserEl, message, ev.message, liveTrace);
        }
      }
    }
    if (!savedDone && !gotError && state.overviewCtx.family === family && state.chatLoadToken === streamTok) {
      gotError = true;
      appendChatErrorWithRetry(
        scope,
        els,
        tempUserEl,
        message,
        "Bağlantı beklenmedik şekilde kesildi.",
        liveTrace
      );
    }
  } catch (err) {
    if (err.name === "AbortError") {
      showToast("Sohbet isteği durduruldu.");
      if (!savedDone) {
        tempUserEl.remove();
        if (els.input && !els.input.value.trim()) {
          els.input.value = message;
        }
      }
    } else {
      showToast(`Sohbet hatası: ${err.message}`, 5000);
      if (!savedDone && !gotError && state.overviewCtx.family === family && state.chatLoadToken === streamTok) {
        gotError = true;
        appendChatErrorWithRetry(scope, els, tempUserEl, message, err.message, liveTrace);
      }
    }
  } finally {
    refreshQuota();
    if (state.chatAbort[scope] === ctrl) {
      state.chatAbort[scope] = null;
      state.chatBusy[scope] = false;
      els.sendBtn.disabled = false;
      els.stopBtn.classList.add("hidden");
      els.live.classList.add("hidden");
    }
  }
}

["coaching", "deckbuilder"].forEach((scope) => {
  const els = chatEls(scope);
  els.form?.addEventListener("submit", (e) => {
    e.preventDefault();
    sendDeckChat(scope);
  });
  els.stopBtn?.addEventListener("click", () => {
    if (state.chatAbort[scope]) {
      state.chatAbort[scope].abort();
      state.chatAbort[scope] = null;
    }
  });
});

document.querySelectorAll(".chat-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    const scope = chip.dataset.chatScope;
    const prompt = chip.dataset.chatPrompt;
    if (scope && prompt) sendDeckChat(scope, prompt);
  });
});

document.querySelectorAll("[data-chat-clear]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const scope = btn.dataset.chatClear;
    const { family } = state.overviewCtx;
    if (!family || !scope) return;
    if (state.chatAbort[scope]) {
      state.chatAbort[scope].abort();
      state.chatAbort[scope] = null;
    }
    try {
      await api(
        `/api/deck-chat?deck_family=${encodeURIComponent(family)}&scope=${encodeURIComponent(scope)}`,
        { method: "DELETE" }
      );
      renderDeckChatList(scope, []);
      showToast("Sohbet geçmişi temizlendi.");
    } catch (err) {
      showToast(`Temizlenemedi: ${err.message}`);
    }
  });
});

async function regenerateRecsWithChat(btn, targetDeck, switchToOverview = false) {
  if (!state.hasApiKey) {
    openSettingsModal();
    showToast("Önce Gemini API anahtarını gir.");
    return;
  }
  if (!targetDeck) return;
  const origTxt = btn.textContent;
  btn.disabled = true;
  btn.textContent = "⏳ Öneriler güncelleniyor...";
  try {
    const updatedRec = await api("/api/decks/recommendations", {
      method: "POST",
      body: JSON.stringify({
        deck_name: targetDeck,
        format_name: activeFormatValue(),
      }),
    });
    if (switchToOverview) {
      const fam = state.matches.find((m) => m.deck_name === targetDeck)?.deck_family || targetDeck;
      const crossTarget = `deck:${targetDeck}`;
      await selectDeckOverview(fam, crossTarget, targetDeck);
      document.querySelectorAll("#ovTabs .tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll("#deckOverview .ov-tab-content").forEach((c) => c.classList.remove("active"));
      document.querySelector('#ovTabs .tab[data-ovtab="recs"]')?.classList.add("active");
      $("ov-tab-recs")?.classList.add("active");
    }
    renderDeckRecommendation(updatedRec, targetDeck);
    showToast(`${targetDeck} kart önerileri yazışmaya göre güncellendi!`);
    $("ovRecsContent")?.scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (err) {
    showToast(`Güncelleme hatası: ${err.message}`, 5500);
  } finally {
    btn.disabled = false;
    btn.textContent = origTxt;
  }
}

$("chatRegenRecsBtn")?.addEventListener("click", (e) => {
  const targetDeck = state.overviewCtx.concreteDeck || state.overviewCtx.family;
  regenerateRecsWithChat(e.currentTarget, targetDeck, false);
});

$("qaUpdateRecsBtn")?.addEventListener("click", (e) => {
  const targetDeck = state.currentMatch?.deck_name;
  regenerateRecsWithChat(e.currentTarget, targetDeck, true);
});

$("ovFormatSelect")?.addEventListener("change", (e) => {
  if ($("advisorFormatSelect")) $("advisorFormatSelect").value = e.target.value;
  updateChatVersionBadges();
});
$("advisorFormatSelect")?.addEventListener("change", (e) => {
  if ($("ovFormatSelect")) $("ovFormatSelect").value = e.target.value;
  updateChatVersionBadges();
});

// --- Kurulum Rehberi (Ayarlar & Kurulum Modal icindeki sekme) ---

async function refreshSetupStatus() {
  const s = await api("/api/settings");
  applySettingsStatusBadges(s);
}

$("bannerOpenSetupBtn")?.addEventListener("click", () => openSettingsModal("guide"));
$("setupRefreshBtn")?.addEventListener("click", async () => {
  await api("/api/sync", { method: "POST" }).catch(() => {});
  await refreshSetupStatus().catch(() => {});
  await loadSummaryAndMatches().catch(() => {});
  showToast("Kurulum durumu yenilendi.");
});

document.querySelectorAll("[data-open-url]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    try {
      await api("/api/system/open-url", {
        method: "POST",
        body: JSON.stringify({ url: btn.dataset.openUrl }),
      });
    } catch (err) {
      showToast(`Bağlantı açılamadı: ${err.message}`);
    }
  });
});

async function pickFolderInto(settingKey, targetInput = null) {
  try {
    let selectedPath = null;
    if (window.pywebview?.api?.pick_mtga_dir) {
      selectedPath = await window.pywebview.api.pick_mtga_dir();
    } else {
      const res = await api("/api/system/pick-mtga-dir", { method: "POST" });
      selectedPath = res.path || null;
    }
    if (selectedPath) {
      if (targetInput) {
        targetInput.value = selectedPath;
      } else {
        await api("/api/settings", { method: "POST", body: JSON.stringify({ [settingKey]: selectedPath }) });
        await refreshSetupStatus();
        await loadSummaryAndMatches();
      }
      showToast(`Klasör seçildi: ${selectedPath}`);
    }
  } catch (err) {
    showToast(`Klasör seçici kullanılamıyor: ${err.message}`);
  }
}

$("setupPickDirBtn")?.addEventListener("click", () => pickFolderInto("mtga_dir", null));
$("pickMtgaDirBtn")?.addEventListener("click", () => pickFolderInto("mtga_dir", $("mtgaDirInput")));
$("setupPickOverwolfBtn")?.addEventListener("click", () => pickFolderInto("overwolf_dir", null));
$("pickOverwolfDirBtn")?.addEventListener("click", () => pickFolderInto("overwolf_dir", $("overwolfDirInput")));
$("setupPasteApiBtn")?.addEventListener("click", () => pasteIntoInput($("setupApiInput")));
$("pasteApiKeyBtn")?.addEventListener("click", () => pasteIntoInput($("apiKeyInput")));
$("comparePasteBtn")?.addEventListener("click", () => pasteIntoInput($("compareTextarea")));

$("setupSaveApiBtn")?.addEventListener("click", async () => {
  const val = ($("setupApiInput")?.value || "").trim();
  if (!val) return showToast("Önce Gemini API anahtarını yapıştır.");
  try {
    await api("/api/settings", { method: "POST", body: JSON.stringify({ gemini_api_key: val }) });
    $("setupApiInput").value = "";
    await refreshSetupStatus();
    await loadSummaryAndMatches();
    showToast("Gemini API anahtarı DPAPI ile şifrelenip kaydedildi!");
  } catch (err) {
    showToast(`Kaydedilemedi: ${err.message}`);
  }
});

$("openDataDirBtn")?.addEventListener("click", async () => {
  try {
    await api("/api/system/open-data-dir", { method: "POST" });
  } catch (err) {
    showToast(`Klasör açılamadı: ${err.message}`);
  }
});

// --- Soldan saga yukleme dalgasi (shimmer wave) yonetimi ---
(function initImageWaveLoader() {
  const WRAP_SEL = ".scene-card-thumb-wrap, .deck-card-img-wrap, .swap-thumb-wrap, .card-hover-preview";

  function clearIfReady(img) {
    if (!img || img.tagName !== "IMG") return;
    const wrap = img.closest(WRAP_SEL);
    if (!wrap || !wrap.classList.contains("is-loading")) return;
    if (img.complete) {
      wrap.classList.remove("is-loading");
    }
  }

  document.addEventListener(
    "load",
    (e) => {
      const target = e.target;
      if (target?.tagName === "IMG") {
        target.closest(WRAP_SEL)?.classList.remove("is-loading");
      }
    },
    true
  );

  document.addEventListener(
    "error",
    (e) => {
      const target = e.target;
      if (target?.tagName === "IMG") {
        target.closest(WRAP_SEL)?.classList.remove("is-loading");
      }
    },
    true
  );

  const observer = new MutationObserver((mutations) => {
    for (const mut of mutations) {
      for (const node of mut.addedNodes) {
        if (node.nodeType !== 1) continue;
        if (node.tagName === "IMG") clearIfReady(node);
        else node.querySelectorAll?.("img").forEach(clearIfReady);
      }
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });
})();

// --- Global kart önizleme (hover) ---
(function initCardPreview() {
  const box = $("cardHoverPreview");
  const img = $("cardHoverImg");
  let activeName = null;

  function positionBox(e) {
    const pad = 16;
    const w = 256;
    const h = 356;
    let x = e.clientX + pad;
    let y = e.clientY - 40;
    if (x + w > window.innerWidth) x = e.clientX - w - pad;
    if (y + h > window.innerHeight) y = window.innerHeight - h - pad;
    if (y < pad) y = pad;
    if (x < pad) x = pad;
    box.style.left = `${x}px`;
    box.style.top = `${y}px`;
  }

  document.addEventListener("mouseover", (e) => {
    const target = e.target.closest("[data-card-preview]");
    if (!target) return;
    const name = target.dataset.cardPreview;
    if (!name) return;
    if (activeName !== name) {
      activeName = name;
      box.classList.add("is-loading");
      img.src = cardImgUrl(name);
      if (img.complete && img.naturalWidth > 0) {
        box.classList.remove("is-loading");
      }
    }
    positionBox(e);
    box.classList.remove("hidden");
  });

  document.addEventListener("mousemove", (e) => {
    if (!box.classList.contains("hidden")) positionBox(e);
  });

  document.addEventListener("mouseout", (e) => {
    const target = e.target.closest("[data-card-preview]");
    if (!target) return;
    if (e.relatedTarget && target.contains(e.relatedTarget)) return;
    activeName = null;
    box.classList.add("hidden");
  });
})();

// --- Gemini Free API Kota Gostergesi & Yonlendirme ---
function renderQuotaWidget(q) {
  if (!q) return;
  const pillBtn = $("quotaPillBtn");
  const dot = $("quotaDot");
  const pillText = $("quotaPillText");
  const pop = $("quotaPopover");
  if (!pillBtn || !dot || !pillText || !pop) return;

  const st = q.overall_state || "ok";
  pillBtn.classList.remove("ok", "warn", "busy", "exhausted");
  pillBtn.classList.add(st);
  dot.classList.remove("ok", "warn", "busy", "exhausted");
  dot.classList.add(st);
  pillText.textContent = q.pill_text || "API: -";

  function renderModelRow(m, inactive = false) {
    const roles = (m.roles || [])
      .map((r) => `<span class="badge ${r === "Strateji" ? "badge-gold" : "badge-neutral"}">${escapeHtml(r)}</span>`)
      .join("");
    const thinkChip =
      !inactive && m.thinking_info
        ? `<div class="quota-thinking-chip">🧠 ${escapeHtml(m.thinking_info)}</div>`
        : "";
    const cool =
      m.cooldown_sec > 0
        ? ` • Bekleme: ${m.cooldown_sec < 60 ? `${m.cooldown_sec} sn` : `${Math.ceil(m.cooldown_sec / 60)} dk`}`
        : "";
    const errParts = [];
    if (m.rpd_429_today > 0) errParts.push(`${m.rpd_429_today}x 429 RPD`);
    if (m.rpm_429_today > 0) errParts.push(`${m.rpm_429_today}x 429 RPM`);
    if (m.busy_503_today > 0) errParts.push(`${m.busy_503_today}x 503`);
    if (m.timeout_today > 0) errParts.push(`${m.timeout_today}x timeout`);
    const errNote = errParts.length ? ` • Bugün ${errParts.join(", ")}` : "";
    return `
      <div class="quota-model-row ${inactive ? "is-inactive" : ""}">
        <div class="quota-model-top">
          <span class="quota-model-name">${escapeHtml(m.label)} ${roles}</span>
          <span class="muted">${m.used_today} / ${m.rpd_limit}</span>
        </div>
        ${thinkChip}
        <div class="quota-bar-track">
          <div class="quota-bar-fill ${escapeHtml(m.state)}" style="width:${Math.max(2, m.pct)}%"></div>
        </div>
        <div class="quota-model-sub">
          <span>Dakikalık (RPM): ${m.rpm_used}/${m.rpm_limit}${escapeHtml(cool)}</span>
          <span>${m.pct}%${escapeHtml(errNote)}</span>
        </div>
      </div>
    `;
  }

  const allModels = q.models || [];
  const activeModels = allModels.filter((m) => m.is_active !== false);
  const inactiveModels = allModels.filter((m) => m.is_active === false);
  const modelsHtml =
    activeModels.map((m) => renderModelRow(m, false)).join("") +
    (inactiveModels.length
      ? `<div class="quota-inactive-head">Bugün denenen diğer modeller</div>` +
        inactiveModels.map((m) => renderModelRow(m, true)).join("")
      : "");

  const ecoBtnHtml = q.can_switch_eco
    ? `<button type="button" id="quotaSwitchEcoBtn" class="btn btn-gold btn-xs" style="align-self:flex-start">⚡ Ekonomik Moda Geç (Flash-Lite)</button>`
    : "";

  pop.innerHTML = `
    <div class="quota-head">
      <div>
        <strong>⚡ Gemini Free API Durumu</strong>
        <div class="quota-reset">Günlük sıfırlanma: ~${escapeHtml(q.reset_in_text || "-")} (PT)</div>
      </div>
      <button type="button" id="quotaRefreshBtn" class="btn btn-secondary btn-xs" title="Yenile">↻</button>
    </div>
    <div class="quota-guidance ${escapeHtml(st)}">
      <span>${escapeHtml(q.guidance || "")}</span>
      ${ecoBtnHtml}
    </div>
    <div class="quota-models">${modelsHtml}</div>
    <div class="quota-actions">
      <button type="button" id="quotaOpenUsageBtn" class="btn btn-secondary btn-xs">↗ AI Studio Kota / Plan</button>
      <button type="button" id="quotaOpenSettingsBtn" class="btn btn-secondary btn-xs">⚙ Model Ayarları</button>
    </div>
    <div class="quota-footnote">Not: Google AI Studio gerçek kotayı dışarıya API ile vermez; sayaçlar bu cihazdaki isteklerden ve 429/503 yanıtlarından hesaplanır.</div>
  `;

  pop.querySelector("#quotaRefreshBtn")?.addEventListener("click", async () => {
    await refreshQuota();
    showToast("API kota durumu yenilendi.");
  });
  pop.querySelector("#quotaSwitchEcoBtn")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const ecoModel = q.fallback_model || "gemini-3.5-flash-lite";
      await api("/api/settings", {
        method: "POST",
        body: JSON.stringify({ gemini_strategy_model: ecoModel, gemini_match_model: ecoModel }),
      });
      await loadSummaryAndMatches();
      showToast("Strateji ve maç modelleri Gemini 3.5 Flash-Lite'a geçirildi!");
    } catch (err) {
      showToast(`Model değiştirilemedi: ${err.message}`);
    } finally {
      btn.disabled = false;
    }
  });
  pop.querySelector("#quotaOpenUsageBtn")?.addEventListener("click", async () => {
    try {
      await api("/api/system/open-url", {
        method: "POST",
        body: JSON.stringify({ url: "https://aistudio.google.com/usage" }),
      });
    } catch (err) {
      showToast(`Bağlantı açılamadı: ${err.message}`);
    }
  });
  pop.querySelector("#quotaOpenSettingsBtn")?.addEventListener("click", () => {
    pop.classList.add("hidden");
    openSettingsModal("general");
  });
}

async function refreshQuota() {
  try {
    const q = await api("/api/quota");
    renderQuotaWidget(q);
  } catch {
    // sessizce yoksay
  }
}

$("quotaPillBtn")?.addEventListener("click", (e) => {
  e.stopPropagation();
  const pop = $("quotaPopover");
  if (!pop) return;
  const opening = pop.classList.contains("hidden");
  pop.classList.toggle("hidden", !opening);
  if (opening) refreshQuota();
});

document.addEventListener("click", (e) => {
  const pop = $("quotaPopover");
  if (!pop || pop.classList.contains("hidden")) return;
  if (!e.target.closest(".quota-wrap")) pop.classList.add("hidden");
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") $("quotaPopover")?.classList.add("hidden");
});

loadSummaryAndMatches().catch((err) => showToast(`Başlatma hatası: ${err.message}`));
