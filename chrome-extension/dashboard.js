let state = {
  report: null,
  settings: {},
  historyIndex: null,
  currentWindow: "3d",
  currentChartWindow: "3d",
  selectedGenreDrill: "",
  isCloudData: false
};

const $ = (id) => document.getElementById(id);

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtViews(v) {
  const n = Number(v || 0);
  if (n >= 100000000) return `${(n / 100000000).toFixed(2)}亿`;
  if (n >= 10000) return `${(n / 10000).toFixed(1)}万`;
  return n.toLocaleString("en-US");
}

function sendMsg(payload) {
  return new Promise((resolve) => {
    try {
      chrome.runtime.sendMessage(payload, (resp) => {
        if (chrome.runtime.lastError) {
          resolve({ ok: false, error: chrome.runtime.lastError.message });
        } else {
          resolve(resp || { ok: false, error: "empty response" });
        }
      });
    } catch (e) {
      resolve({ ok: false, error: e.message });
    }
  });
}

function showBanner(html, type = "info") {
  const el = $("statusBanner");
  el.innerHTML = html;
  el.className = "banner" + (type === "warn" ? " warn" : type === "danger" ? " danger" : "");
}

function hideBanner() {
  $("statusBanner").className = "banner hidden";
}

function switchTab(tabId) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabId);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tabId}`);
  });
}

async function loadInitialData() {
  const resp = await sendMsg({ type: "GET_STATE" });
  if (resp && resp.ok) {
    state.settings = resp.settings || {};
    state.historyIndex = resp.cachedHistoryIndex || null;
  }

  let loaded = null;
  let fromCloud = false;
  if (resp && resp.cachedReport && resp.cachedReport.meta) {
    loaded = resp.cachedReport;
    fromCloud = Boolean(state.settings.cloudBaseUrl);
  }
  if (!loaded) {
    try {
      const r = await fetch("fallback_report.json");
      if (r.ok) loaded = await r.json();
    } catch (_) {}
  }

  state.report = loaded;
  state.isCloudData = fromCloud;
  populateSettingsForm();
  renderAll();

  if (!state.settings.cloudBaseUrl) {
    showBanner(
      `当前展示为内置实测快照（<strong>${esc(loaded?.meta?.date || "—")}</strong>）。要每天早上自动从云端更新，请到 <button class="link-btn" id="jumpSettingsBtn">「5. 云端部署 & 扩展设置」</button> 绑定你的 GitHub Pages 数据地址。`,
      "warn"
    );
    const j = $("jumpSettingsBtn");
    if (j) j.addEventListener("click", () => switchTab("settings"));
  } else if (resp && resp.lastSyncError) {
    showBanner(`上次云端同步失败：${esc(resp.lastSyncError)}（当前显示缓存数据）。`, "danger");
  } else {
    hideBanner();
  }
}

function renderAll() {
  const r = state.report;
  if (!r) return;
  const m = r.meta || {};
  const list3d = r.yt_top30_3d || [];
  const list7d = r.yt_top30_7d || [];
  const ga = r.genre_analysis || {};
  const tc = r.trend_comparison || {};
  const dom = r.domestic_top3_adaptation || {};

  // Sync pill & date selector
  const pill = $("syncPill");
  pill.textContent = state.isCloudData ? `☁️ 云端 · ${m.date || ""}` : `📦 快照 · ${m.date || ""}`;
  pill.className = "sync-pill" + (state.isCloudData ? " cloud" : "");

  const ds = $("dateSelect");
  const dates = (state.historyIndex && state.historyIndex.dates && state.historyIndex.dates.length)
    ? state.historyIndex.dates
    : [m.date || "latest"];
  ds.innerHTML = dates.map((d) => `<option value="${esc(d)}" ${d === m.date ? "selected" : ""}>${esc(d)}</option>`).join("");

  // KPI cards
  const sum3 = list3d.reduce((a, b) => a + Number(b.views || 0), 0);
  const sum7 = list7d.reduce((a, b) => a + Number(b.views || 0), 0);
  $("kpi3dViews").textContent = fmtViews(sum3);
  $("kpi3dSub").textContent = `共 ${list3d.length} 部 · ≤72h 横屏 ≥10m`;
  $("kpi7dViews").textContent = fmtViews(sum7);
  $("kpi7dSub").textContent = `共 ${list7d.length} 部 · ≤168h 横屏 ≥10m`;

  const t7Top1 = (ga.top3_7d || [])[0];
  const t3Top1 = (ga.top3_3d || [])[0];
  $("kpiTop1").textContent = t7Top1 ? t7Top1.genre : "—";
  $("kpiTop1Sub").textContent = `7天：${t7Top1 ? t7Top1.count + "部" : "—"} · 3天：${t3Top1 ? t3Top1.genre + "(" + t3Top1.count + "部)" : "—"}`;

  const rs0 = (tc.rising_stars || [])[0];
  $("kpiRising").textContent = rs0 ? rs0.genre : (tc.is_same_batch ? "稳定无新黑马" : "—");
  $("kpiRisingSub").textContent = rs0 ? `${rs0.tier} · +${rs0.delta_share_pct}%` : "近3天与7天基本一致";

  $("kpiDomestic").textContent = `${dom.total_dramas || 0} 部`;
  $("kpiDomesticSub").textContent = (dom.groups || []).map((g) => g.genre).join(" / ") || "红果 / 河马 / 抖音";

  renderFilters();
  renderTop30Table();
  renderGenresTab();
  renderTrendTab();
  renderDomesticTab();
  renderDiagnostics();
}

function getActiveList() {
  const r = state.report || {};
  return state.currentWindow === "3d" ? (r.yt_top30_3d || []) : (r.yt_top30_7d || []);
}

function renderFilters() {
  const list = getActiveList();
  const langs = [...new Set(list.map((x) => x.language).filter(Boolean))].sort();
  const genres = [...new Set(list.flatMap((x) => x.genres || []))].sort();

  const curLang = $("filterLang").value;
  const curGenre = $("filterGenre").value;
  $("filterLang").innerHTML = `<option value="">全部语种</option>` + langs.map((l) => `<option value="${esc(l)}" ${l === curLang ? "selected" : ""}>${esc(l)}</option>`).join("");
  $("filterGenre").innerHTML = `<option value="">全部题材标签</option>` + genres.map((g) => `<option value="${esc(g)}" ${g === curGenre ? "selected" : ""}>${esc(g)}</option>`).join("");
}

function renderTop30Table() {
  let rows = [...getActiveList()];
  const q = $("searchTop30").value.trim().toLowerCase();
  const lang = $("filterLang").value;
  const genre = $("filterGenre").value;
  const sortBy = $("sortTop30").value;

  if (q) {
    rows = rows.filter((r) =>
      `${r.title} ${r.channel_name} ${(r.genres || []).join(" ")} ${r.synopsis || ""}`.toLowerCase().includes(q)
    );
  }
  if (lang) rows = rows.filter((r) => r.language === lang);
  if (genre) rows = rows.filter((r) => (r.genres || []).includes(genre));

  if (sortBy === "views") rows.sort((a, b) => Number(b.views) - Number(a.views));
  else if (sortBy === "publish_date") rows.sort((a, b) => String(b.publish_iso || b.publish_date).localeCompare(String(a.publish_iso || a.publish_date)));
  else if (sortBy === "duration_sec") rows.sort((a, b) => Number(b.duration_sec) - Number(a.duration_sec));
  else rows.sort((a, b) => Number(a.rank) - Number(b.rank));

  $("top30CountBadge").textContent = `${rows.length} 部`;
  if (rows.length === 0) {
    $("top30Body").innerHTML = `<tr><td colspan="7" style="text-align:center;color:#94a3b8;padding:28px;">没有符合筛选条件的剧目</td></tr>`;
    return;
  }

  $("top30Body").innerHTML = rows.map((r) => {
    const rkCls = r.rank === 1 ? "top1" : r.rank === 2 ? "top2" : r.rank === 3 ? "top3" : "";
    const ageLabel = r.hours_ago != null ? (r.hours_ago < 24 ? `${Math.round(r.hours_ago)} 小时前` : `${(r.hours_ago / 24).toFixed(1)} 天前`) : "";
    return `
      <tr>
        <td class="col-rk"><span class="rk-badge ${rkCls}">${r.rank}</span></td>
        <td class="col-title">
          <div class="video-cell">
            <img class="thumb" src="${esc(r.thumbnail)}" loading="lazy" alt="" />
            <div class="v-meta">
              <a class="v-title" href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.title)}</a>
              <div class="v-sub">
                <span>📺 ${esc(r.channel_name || "未知频道")}</span>
                <span class="badge-horiz">横屏 ${esc(r.aspect_label || "16:9")}</span>
              </div>
            </div>
          </div>
        </td>
        <td><strong>${esc(r.duration_display)}</strong></td>
        <td>
          <div>${esc(r.publish_date)}</div>
          <div class="views-sub">${esc(ageLabel)}</div>
        </td>
        <td><span class="badge-lang">${esc(r.language)}</span></td>
        <td>
          <div class="views-main">${esc(r.views_display)}</div>
          <div class="views-sub">${Number(r.views || 0).toLocaleString("en-US")}</div>
        </td>
        <td>${(r.genres || []).map((g) => `<span class="tag-chip">${esc(g)}</span>`).join("")}</td>
      </tr>
    `;
  }).join("");
}

function renderTop3Grid(containerId, cards) {
  const el = $(containerId);
  if (!cards || !cards.length) {
    el.innerHTML = `<div class="card-box">暂无统计数据</div>`;
    return;
  }
  el.innerHTML = cards.map((c, idx) => `
    <div class="top3-card r${idx + 1}">
      <div class="top3-badge">${esc(c.badge)}</div>
      <div class="top3-genre">${esc(c.genre)}</div>
      <div class="top3-stats">${c.count} 部 · 渗透率 ${c.share_pct}% · 累计播放 ${esc(c.total_views_display)}</div>
      <div class="top3-summary">${esc(c.summary)}</div>
    </div>
  `).join("");
}

function renderGenresTab() {
  const ga = (state.report && state.report.genre_analysis) || {};
  $("genreOverallSummary").textContent = ga.overall_summary || "—";
  renderTop3Grid("top3Cards3d", ga.top3_3d || []);
  renderTop3Grid("top3Cards7d", ga.top3_7d || []);

  const stats = state.currentChartWindow === "3d" ? (ga.all_stats_3d || []) : (ga.all_stats_7d || []);
  const maxCnt = Math.max(1, ...stats.map((s) => Number(s.count || 0)));
  if (!state.selectedGenreDrill || !stats.some((s) => s.genre === state.selectedGenreDrill)) {
    state.selectedGenreDrill = stats[0] ? stats[0].genre : "";
  }

  $("genreBarChart").innerHTML = stats.slice(0, 14).map((s) => `
    <div class="bar-row ${s.genre === state.selectedGenreDrill ? "active" : ""}" data-genre="${esc(s.genre)}">
      <div class="bar-name">${esc(s.genre)}</div>
      <div class="bar-track"><div class="bar-fill" style="width:${Math.round((s.count / maxCnt) * 100)}%"></div></div>
      <div class="bar-val">${s.count} 部 (${s.share_pct}%)</div>
    </div>
  `).join("");

  $("genreBarChart").querySelectorAll(".bar-row").forEach((row) => {
    row.addEventListener("click", () => {
      state.selectedGenreDrill = row.dataset.genre;
      renderGenresTab();
    });
  });

  const srcList = state.currentChartWindow === "3d" ? (state.report.yt_top30_3d || []) : (state.report.yt_top30_7d || []);
  const matched = srcList.filter((d) => (d.genres || []).includes(state.selectedGenreDrill));
  $("genreDramaDrill").innerHTML = matched.length
    ? matched.map((d) => `
        <div class="drill-item">
          <div>
            <a href="${esc(d.url)}" target="_blank" rel="noopener">#${d.rank} ${esc(d.title)}</a>
            <div style="margin-top:3px;">${(d.genres || []).map((g) => `<span class="tag-chip">${esc(g)}</span>`).join("")}</div>
          </div>
          <div class="drill-meta">${esc(d.views_display)} · ${esc(d.language)}</div>
        </div>
      `).join("")
    : `<div class="helper-text">点击左侧任意题材查看对应上榜剧目</div>`;
}

function renderTrendTab() {
  const tc = (state.report && state.report.trend_comparison) || {};
  const ga = (state.report && state.report.genre_analysis) || {};
  const badge = $("trendBatchBadge");
  if (tc.is_same_batch) {
    badge.textContent = tc.exact_order_match ? "✅ 同一批题材且顺位一致" : "🔁 同一批题材但名次洗牌";
    badge.className = "verdict-badge";
  } else {
    badge.textContent = "⚡ 不是同一批！出现新晋黑马";
    badge.className = "verdict-badge shifted";
  }
  $("trendVerdictText").textContent = tc.verdict || "—";

  const aiText = (state.report.meta || {}).ai_briefing;
  if (aiText) {
    $("aiBriefingBox").textContent = `🤖 AI 晨间总监简报：${aiText}`;
    $("aiBriefingBox").classList.remove("hidden");
  } else {
    $("aiBriefingBox").classList.add("hidden");
  }

  const rs = tc.rising_stars || [];
  $("risingStarsGrid").innerHTML = rs.length
    ? rs.map((x) => `
        <div class="rising-card">
          <div class="rising-tier">🚀 ${esc(x.tier)}</div>
          <div class="rising-genre">${esc(x.genre)}</div>
          <div class="rising-delta">3天第 ${x.rank_3d} 名（${x.share_3d}%） · 较7天 +${x.delta_share_pct}%</div>
          <div class="rising-reason">${esc(x.reason)}</div>
        </div>
      `).join("")
    : `<div class="card-box">近3天与近7天头部题材格局高度一致，暂无突出新晋黑马。</div>`;

  const renderRankList = (elId, arr) => {
    $(elId).innerHTML = (arr || []).slice(0, 8).map((s) => `
      <div class="rank-row">
        <div class="rank-left">
          <span class="rank-num">${s.rank}</span>
          <span class="rank-genre">${esc(s.genre)}</span>
        </div>
        <div class="rank-right">${s.count} 部 · ${s.share_pct}% · ${esc(s.total_views_display)}</div>
      </div>
    `).join("");
  };
  renderRankList("trend7dList", ga.all_stats_7d);
  renderRankList("trend3dList", ga.all_stats_3d);

  const cool = tc.cooling_genres || [];
  if (cool.length) {
    $("coolingBox").classList.remove("hidden");
    $("coolingList").innerHTML = cool.map((c) => `
      <span class="cool-chip">${esc(c.genre)}（7天第 ${c.rank_7d} 名 ${c.share_7d}% → 3天第 ${c.rank_3d || "—"} 名 ${c.share_3d}%）</span>
    `).join("");
  } else {
    $("coolingBox").classList.add("hidden");
  }
}

function renderDomesticTab() {
  const dom = (state.report && state.report.domestic_top3_adaptation) || {};
  $("domesticBasis").textContent = dom.basis || "";
  const groups = dom.groups || [];

  const curG = $("domGenreFilter").value;
  $("domGenreFilter").innerHTML = `<option value="">全部爆火 Top 3 题材</option>` +
    groups.map((g) => `<option value="${esc(g.genre)}" ${g.genre === curG ? "selected" : ""}>Top ${g.genre_rank}：${esc(g.genre)}（${g.actual_count}部）</option>`).join("");

  const pFilter = $("domPlatformFilter").value;
  const q = $("domSearch").value.trim().toLowerCase();

  let totalShown = 0;
  const html = groups
    .filter((g) => !curG || g.genre === curG)
    .map((g) => {
      const dramas = (g.dramas || []).filter((d) => {
        if (pFilter && d.platform !== pFilter) return false;
        if (q) {
          const ua = d.us_adaptation || {};
          const hay = `${d.title} ${d.platform} ${d.plot_hook} ${ua.us_title_idea} ${ua.identity_setting_swap} ${ua.opening_hook_15s} ${ua.horizontal_pacing_note}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });
      totalShown += dramas.length;
      if (!dramas.length) return "";
      const sp = g.platform_split || {};
      const cards = dramas.map((d) => {
        const platCls = d.platform === "红果短剧" ? "plat-hongguo" : d.platform === "河马剧场" ? "plat-hema" : "plat-douyin";
        const ua = d.us_adaptation || {};
        return `
          <div class="dom-card">
            <div class="dom-top">
              <span class="plat-badge ${platCls}">${esc(d.platform)}</span>
              <span class="dom-heat">${esc(d.heat_label || "")}</span>
            </div>
            <div class="dom-title">《${esc(d.title)}》</div>
            <div class="dom-hook">${esc(d.plot_hook || "")}</div>
            <div class="adapt-box">
              <div class="adapt-title">🎬 ${esc(ua.us_title_idea || "欧美改造规划")}</div>
              <div><strong>背景置换：</strong>${esc(ua.identity_setting_swap || "")}</div>
              <div><strong>15秒钩子：</strong>${esc(ua.opening_hook_15s || "")}</div>
              <div><strong>横屏节奏：</strong>${esc(ua.horizontal_pacing_note || "")}</div>
            </div>
          </div>
        `;
      }).join("");
      return `
        <div class="dom-group-head">
          <div class="dom-group-title">🔥 爆火 Top ${g.genre_rank} 题材：${esc(g.genre)}</div>
          <div class="dom-group-split">红果 ${sp["红果短剧"] || 0} 部 · 河马 ${sp["河马剧场"] || 0} 部 · 抖音 ${sp["抖音"] || 0} 部</div>
        </div>
        <div class="dom-grid">${cards}</div>
      `;
    }).join("");

  $("domCountBadge").textContent = `${totalShown} 部`;
  $("domesticContainer").innerHTML = html || `<div class="card-box">没有匹配的国内爆剧</div>`;
}

function renderDiagnostics() {
  const m = (state.report && state.report.meta) || {};
  const items = [
    ["报告日期", m.date || "—"],
    ["生成时间", m.generated_at || "—"],
    ["抓取模式", m.engine || "—"],
    ["扫描候选数", m.candidates_scanned ?? "—"],
    ["核验达标横屏剧", m.verified_total ?? "—"],
    ["滚雪球频道池", `${m.channel_pool_size ?? 0} 个频道`],
    ["时长下限", "≥ 10 分钟（600s）"],
    ["画幅校验", m.orientation || "width > height"]
  ];
  $("metaDiagnostics").innerHTML = items.map(([k, v]) => `
    <div class="diag-item"><div class="diag-k">${esc(k)}</div><div class="diag-v">${esc(v)}</div></div>
  `).join("");
}

function populateSettingsForm() {
  const s = state.settings || {};
  $("inpCloudUrl").value = s.cloudBaseUrl || "";
  $("inpNotifyTime").value = s.notifyTime || "08:30";
  $("inpGhOwner").value = s.ghOwner || "";
  $("inpGhRepo").value = s.ghRepo || "";
  $("inpGhToken").value = s.ghToken || "";
}

function downloadFile(filename, content, mime) {
  const blob = new Blob([content], { type: mime });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1500);
}

function csvCell(v) {
  const s = String(v == null ? "" : v).replace(/"/g, '""');
  return `"${s}"`;
}

function exportCsv() {
  const r = state.report;
  if (!r) return;
  const rows = [
    ["榜单窗口", "排名", "剧名", "频道", "发布时间", "语种", "播放量", "时长", "画幅", "题材标签", "YouTube链接"].map(csvCell).join(",")
  ];
  for (const [label, arr] of [["近3天Top30", r.yt_top30_3d || []], ["近7天Top30", r.yt_top30_7d || []]]) {
    for (const d of arr) {
      rows.push([
        label, d.rank, d.title, d.channel_name, d.publish_date, d.language,
        d.views, d.duration_display, d.aspect_label, (d.genres || []).join("/"), d.url
      ].map(csvCell).join(","));
    }
  }
  rows.push("");
  rows.push(["对应爆火题材", "平台", "国内剧名", "热度说明", "核心看点", "欧美剧名", "背景置换", "15秒钩子", "横屏节奏"].map(csvCell).join(","));
  for (const g of (r.domestic_top3_adaptation?.groups || [])) {
    for (const d of (g.dramas || [])) {
      const ua = d.us_adaptation || {};
      rows.push([
        g.genre, d.platform, d.title, d.heat_label, d.plot_hook,
        ua.us_title_idea, ua.identity_setting_swap, ua.opening_hook_15s, ua.horizontal_pacing_note
      ].map(csvCell).join(","));
    }
  }
  downloadFile(`yt_drama_radar_${r.meta?.date || "report"}.csv`, "\uFEFF" + rows.join("\r\n"), "text/csv;charset=utf-8");
}

function exportMarkdown() {
  const r = state.report;
  if (!r) return;
  const tc = r.trend_comparison || {};
  const ga = r.genre_analysis || {};
  const lines = [
    `# YouTube 横屏短剧每日情报雷达 · ${r.meta?.date || ""}`,
    ``,
    `- **近3天 vs 近7天是否同一批**：${tc.is_same_batch ? "是" : "否（已洗牌）"}`,
    `- **趋势结论**：${tc.verdict || ""}`,
    ``,
    `## 题材分类总结`,
    ga.overall_summary || "",
    ``,
    `### 近 3 天 Top 3`,
    ...(ga.top3_3d || []).map((c) => `- **${c.badge}：${c.genre}** — ${c.summary}`),
    ``,
    `### 近 7 天 Top 3`,
    ...(ga.top3_7d || []).map((c) => `- **${c.badge}：${c.genre}** — ${c.summary}`),
    ``,
    `## 国内 45 部同题材爆剧 & 欧美改造规划`
  ];
  for (const g of (r.domestic_top3_adaptation?.groups || [])) {
    lines.push(``, `### Top ${g.genre_rank}：${g.genre}（${g.actual_count}部）`);
    for (const d of (g.dramas || [])) {
      const ua = d.us_adaptation || {};
      lines.push(`- **[${d.platform}] 《${d.title}》**：${ua.us_title_idea || ""} ｜ ${ua.identity_setting_swap || ""} ｜ 钩子：${ua.opening_hook_15s || ""}`);
    }
  }
  downloadFile(`yt_drama_radar_${r.meta?.date || "report"}.md`, lines.join("\n"), "text/markdown;charset=utf-8");
}

// Event bindings
document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.addEventListener("click", () => switchTab(b.dataset.tab));
  });

  document.querySelectorAll("#tab-top30 .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      state.currentWindow = b.dataset.window;
      document.querySelectorAll("#tab-top30 .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
      renderFilters();
      renderTop30Table();
    });
  });

  document.querySelectorAll("#tab-genres .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      state.currentChartWindow = b.dataset.chart;
      document.querySelectorAll("#tab-genres .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
      renderGenresTab();
    });
  });

  ["searchTop30", "filterLang", "filterGenre", "sortTop30"].forEach((id) => {
    $(id).addEventListener("input", renderTop30Table);
    $(id).addEventListener("change", renderTop30Table);
  });

  ["domGenreFilter", "domPlatformFilter", "domSearch"].forEach((id) => {
    $(id).addEventListener("input", renderDomesticTab);
    $(id).addEventListener("change", renderDomesticTab);
  });

  $("btnExportCsv").addEventListener("click", exportCsv);
  $("btnExportMd").addEventListener("click", exportMarkdown);

  $("btnSyncCloud").addEventListener("click", async () => {
    $("btnSyncCloud").disabled = true;
    $("btnSyncCloud").textContent = "同步中...";
    const res = await sendMsg({ type: "SYNC_CLOUD", notify: false });
    $("btnSyncCloud").disabled = false;
    $("btnSyncCloud").textContent = "↻ 同步云端最新日报";
    if (res && res.ok && res.report) {
      state.report = res.report;
      state.isCloudData = true;
      renderAll();
      showBanner(`✅ 已从云端同步最新日报（<strong>${esc(res.date)}</strong>）。`, "info");
    } else {
      showBanner(`同步失败：${esc(res?.error || "未知错误")}（请检查「5. 云端部署 & 扩展设置」中的云端 URL）。`, "danger");
    }
  });

  $("btnTriggerCloud").addEventListener("click", async () => {
    $("btnTriggerCloud").disabled = true;
    const res = await sendMsg({ type: "TRIGGER_WORKFLOW" });
    $("btnTriggerCloud").disabled = false;
    if (res && res.ok) showBanner(`⚡ ${esc(res.message)}`, "info");
    else showBanner(`触发失败：${esc(res?.error || "未知错误")}`, "warn");
  });

  $("btnSaveSettings").addEventListener("click", async () => {
    const newSettings = {
      cloudBaseUrl: $("inpCloudUrl").value.trim().replace(/\/+$/, ""),
      notifyTime: $("inpNotifyTime").value || "08:30",
      ghOwner: $("inpGhOwner").value.trim(),
      ghRepo: $("inpGhRepo").value.trim(),
      ghToken: $("inpGhToken").value.trim()
    };
    const msgEl = $("settingsMsg");
    msgEl.textContent = "正在保存并测试连接...";
    msgEl.className = "settings-msg";
    await sendMsg({ type: "SAVE_SETTINGS", settings: newSettings });
    state.settings = newSettings;

    if (!newSettings.cloudBaseUrl) {
      msgEl.textContent = "设置已保存（未填云端 URL，目前仍使用内置快照）。";
      msgEl.className = "settings-msg ok";
      return;
    }
    const syncRes = await sendMsg({ type: "SYNC_CLOUD", notify: false });
    if (syncRes && syncRes.ok && syncRes.report) {
      state.report = syncRes.report;
      state.isCloudData = true;
      renderAll();
      hideBanner();
      msgEl.textContent = `✅ 连接成功！已同步 ${syncRes.date} 云端日报。`;
      msgEl.className = "settings-msg ok";
    } else {
      msgEl.textContent = `❌ 保存成功，但拉取失败：${syncRes?.error || "请确认 URL 可公开访问且包含 latest_report.json"}`;
      msgEl.className = "settings-msg err";
    }
  });

  $("btnClearCache").addEventListener("click", async () => {
    await chrome.storage.local.remove(["cachedReport", "cachedHistoryIndex", "lastSyncedDate", "lastSyncError"]);
    await loadInitialData();
  });

  $("dateSelect").addEventListener("change", async () => {
    const d = $("dateSelect").value;
    if (!state.settings.cloudBaseUrl || !d) return;
    try {
      const r = await fetch(`${state.settings.cloudBaseUrl}/snapshots/${encodeURIComponent(d)}.json?t=${Date.now()}`);
      if (r.ok) {
        state.report = await r.json();
        renderAll();
      }
    } catch (_) {}
  });

  loadInitialData();
});
