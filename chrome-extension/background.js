const DEFAULT_SETTINGS = {
  cloudBaseUrl: "",
  notifyTime: "08:30",
  ghOwner: "",
  ghRepo: "",
  ghBranch: "main",
  ghToken: ""
};

async function getSettings() {
  const data = await chrome.storage.local.get(["settings"]);
  return { ...DEFAULT_SETTINGS, ...(data.settings || {}) };
}

function normalizeBaseUrl(url) {
  return (url || "").trim().replace(/\/+$/, "");
}

function getNextAlarmTime(hhmm) {
  const [hh, mm] = (hhmm || "08:30").split(":").map((n) => parseInt(n, 10) || 0);
  const now = new Date();
  const target = new Date();
  target.setHours(hh, mm, 0, 0);
  if (target.getTime() <= now.getTime() + 5000) {
    target.setDate(target.getDate() + 1);
  }
  return target.getTime();
}

async function scheduleMorningAlarm() {
  const s = await getSettings();
  await chrome.alarms.clear("yt_radar_morning_sync");
  chrome.alarms.create("yt_radar_morning_sync", {
    when: getNextAlarmTime(s.notifyTime),
    periodInMinutes: 1440
  });
  chrome.alarms.create("yt_radar_periodic_check", {
    periodInMinutes: 180
  });
}

async function syncFromCloud(showNotification = false) {
  const s = await getSettings();
  const base = normalizeBaseUrl(s.cloudBaseUrl);
  if (!base) {
    return { ok: false, error: "尚未配置云端数据目录 URL" };
  }
  try {
    const bust = `?t=${Date.now()}`;
    const res = await fetch(`${base}/latest_report.json${bust}`, { cache: "no-store" });
    if (!res.ok) {
      throw new Error(`HTTP ${res.status} (${base}/latest_report.json)`);
    }
    const report = await res.json();
    if (!report || !report.meta || !Array.isArray(report.yt_top30_7d)) {
      throw new Error("云端 JSON 结构不合法（缺少 meta 或 yt_top30_7d）");
    }

    let historyIndex = null;
    try {
      const hr = await fetch(`${base}/history_index.json${bust}`, { cache: "no-store" });
      if (hr.ok) historyIndex = await hr.json();
    } catch (_) {}

    const prev = await chrome.storage.local.get(["lastSyncedDate"]);
    const newDate = report.meta.date || "";
    const isNewDay = newDate && prev.lastSyncedDate !== newDate;

    await chrome.storage.local.set({
      cachedReport: report,
      cachedHistoryIndex: historyIndex,
      lastSyncedAt: new Date().toISOString(),
      lastSyncedDate: newDate,
      lastSyncError: ""
    });

    const badgeText = newDate ? newDate.slice(5).replace("-", "") : "OK";
    chrome.action.setBadgeText({ text: isNewDay ? "NEW" : badgeText });
    chrome.action.setBadgeBackgroundColor({ color: isNewDay ? "#f43f5e" : "#0891b2" });

    if (showNotification || isNewDay) {
      const top1 = ((report.genre_analysis || {}).top3_3d || [])[0];
      const rising = ((report.trend_comparison || {}).rising_stars || [])[0];
      const body =
        `报告日期：${newDate} | 近3天 ${(report.yt_top30_3d || []).length} 部 / 近7天 ${(report.yt_top30_7d || []).length} 部\n` +
        `3天榜首题材：${top1 ? top1.genre : "—"}${rising ? ` · 后起之秀：${rising.genre}` : ""}`;
      chrome.notifications.create({
        type: "basic",
        iconUrl: "icons/icon128.png",
        title: "YouTube 横屏短剧日报已更新",
        message: body
      });
    }
    return { ok: true, date: newDate, report };
  } catch (err) {
    const msg = err && err.message ? err.message : String(err);
    await chrome.storage.local.set({ lastSyncError: msg });
    return { ok: false, error: msg };
  }
}

async function triggerGithubWorkflow() {
  const s = await getSettings();
  if (!s.ghOwner || !s.ghRepo || !s.ghToken) {
    return { ok: false, error: "请先在「云端部署 & 扩展设置」填写 GitHub 用户名、仓库名和 Token。" };
  }
  const url = `https://api.github.com/repos/${encodeURIComponent(s.ghOwner)}/${encodeURIComponent(s.ghRepo)}/actions/workflows/daily_radar.yml/dispatches`;
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${s.ghToken.trim()}`,
        "Content-Type": "application/json"
      },
      body: JSON.stringify({ ref: s.ghBranch || "main" })
    });
    if (res.status === 204 || res.ok) {
      return { ok: true, message: "已成功触发云端 GitHub Actions 抓取任务！约 2–4 分钟后点「从云端同步最新日报」查看。" };
    }
    const errText = await res.text();
    throw new Error(`HTTP ${res.status}: ${errText.slice(0, 160)}`);
  } catch (err) {
    return { ok: false, error: err && err.message ? err.message : String(err) };
  }
}

async function openOrFocusDashboard() {
  const url = chrome.runtime.getURL("dashboard.html");
  const tabs = await chrome.tabs.query({ url });
  if (tabs && tabs.length > 0) {
    await chrome.tabs.update(tabs[0].id, { active: true });
    if (tabs[0].windowId) {
      await chrome.windows.update(tabs[0].windowId, { focused: true });
    }
  } else {
    await chrome.tabs.create({ url });
  }
}

chrome.runtime.onInstalled.addListener(async () => {
  await scheduleMorningAlarm();
});

chrome.runtime.onStartup.addListener(async () => {
  await scheduleMorningAlarm();
  await syncFromCloud(false);
});

chrome.action.onClicked.addListener(async () => {
  chrome.action.setBadgeText({ text: "" });
  await openOrFocusDashboard();
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === "yt_radar_morning_sync") {
    await syncFromCloud(true);
  } else if (alarm.name === "yt_radar_periodic_check") {
    await syncFromCloud(false);
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || !msg.type) return false;
  (async () => {
    if (msg.type === "SYNC_CLOUD") {
      sendResponse(await syncFromCloud(Boolean(msg.notify)));
    } else if (msg.type === "TRIGGER_WORKFLOW") {
      sendResponse(await triggerGithubWorkflow());
    } else if (msg.type === "SAVE_SETTINGS") {
      const merged = { ...(await getSettings()), ...(msg.settings || {}) };
      await chrome.storage.local.set({ settings: merged });
      await scheduleMorningAlarm();
      sendResponse({ ok: true, settings: merged });
    } else if (msg.type === "GET_STATE") {
      const stored = await chrome.storage.local.get([
        "settings",
        "cachedReport",
        "cachedHistoryIndex",
        "lastSyncedAt",
        "lastSyncError"
      ]);
      sendResponse({
        ok: true,
        settings: { ...DEFAULT_SETTINGS, ...(stored.settings || {}) },
        cachedReport: stored.cachedReport || null,
        cachedHistoryIndex: stored.cachedHistoryIndex || null,
        lastSyncedAt: stored.lastSyncedAt || "",
        lastSyncError: stored.lastSyncError || ""
      });
    } else {
      sendResponse({ ok: false, error: "unknown message type" });
    }
  })();
  return true;
});
