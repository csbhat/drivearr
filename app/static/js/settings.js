import { api } from "./api.js";
import { $, applyRemoteProviderLabels, formatBytes, toast } from "./dom.js";
import { state, ui } from "./state.js";

const RCLONE_SUBPATHS_KEY = "drivearr_rclone_subpaths";

export function parseJellyfinPublicUrl(rawUrl) {
  const trimmed = String(rawUrl || "").trim().replace(/\/+$/, "");
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return { url: trimmed, host: parsed.host || parsed.hostname };
  } catch (_) {
    return null;
  }
}

export function isLocalOrLanHostname(hostname) {
  const raw = String(hostname || "")
    .trim()
    .toLowerCase()
    .replace(/^\[|\]$/g, "")
    .replace(/\.$/, "");
  if (!raw) return false;
  if (raw === "localhost" || raw === "::1" || raw.endsWith(".local")) return true;
  if (raw.includes(":")) {
    return /^(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f]):/i.test(raw);
  }
  const parts = raw.split(".");
  if (parts.length !== 4) return false;
  const octets = parts.map((p) => (/^\d+$/.test(p) ? Number(p) : -1));
  if (octets.some((n) => n < 0 || n > 255)) return false;
  const [a, b] = octets;
  if (a === 10 || a === 127) return true;
  if (a === 192 && b === 168) return true;
  if (a === 172 && b >= 16 && b <= 31) return true;
  if (a === 100 && b >= 64 && b <= 127) return true;
  return false;
}

export function getPreferredJellyfinUrl(hostname = window.location.hostname) {
  const lanInfo = parseJellyfinPublicUrl(state.jellyfinLanUrl);
  const pubInfo = parseJellyfinPublicUrl(state.jellyfinPublicUrl);
  if (isLocalOrLanHostname(hostname) && lanInfo) {
    return lanInfo.url;
  }
  if (pubInfo) {
    return pubInfo.url;
  }
  return lanInfo ? lanInfo.url : "";
}

export async function loadHealth() {
  try {
    const data = await api("/api/health?deep=true");
    const free = formatBytes(data.disk.free_bytes);
    const total = formatBytes(data.disk.total_bytes);
    const pct = data.disk.total_bytes
      ? Math.round((data.disk.used_bytes / data.disk.total_bytes) * 100)
      : 0;
    const diskPill = $("#disk-pill");
    const diskLabel = $("#disk-label");
    const minFreeBytes = Number(data.disk.min_free_bytes || 0);
    const freeBytes = Number(data.disk.free_bytes || 0);
    const isCritical = minFreeBytes > 0 && freeBytes < minFreeBytes * 0.5;
    const isLow = Boolean(data.disk.low_disk) || (minFreeBytes > 0 && freeBytes < minFreeBytes);

    diskPill.classList.remove("warn", "danger");
    if (isCritical) {
      diskPill.classList.add("danger");
      diskLabel.textContent = `${free} free · Low`;
    } else if (isLow) {
      diskPill.classList.add("warn");
      diskLabel.textContent = `${free} free · Low`;
    } else {
      diskLabel.textContent = `${free} free`;
    }
    const diskTitleParts = [`${free} free of ${total} (${pct}% used)`, data.disk.path];
    if (minFreeBytes > 0) {
      diskTitleParts.push(`Min free guard: ${data.disk.min_free_gib} GiB`);
    }
    diskPill.title = diskTitleParts.filter(Boolean).join(" · ");
    $("#disk-bar-fill").style.width = `${pct}%`;

    const prevPreferredUrl = getPreferredJellyfinUrl();
    state.jellyfinPublicUrl = data.jellyfin_public_url || "";
    state.jellyfinLanUrl = data.jellyfin_lan_url || "";
    state.jellyfinServerId = (data.jellyfin && data.jellyfin.server_id) || "";
    state.jellyfinConnected = Boolean(data.jellyfin && data.jellyfin.authenticated);
    const nextPreferredUrl = getPreferredJellyfinUrl();

    const warning = $("#jellyfin-warning");
    if (warning) {
      if (state.jellyfinConnected || (data.jellyfin.authenticated === null && data.jellyfin.configured)) {
        warning.classList.add("hidden");
      } else {
        warning.classList.remove("hidden");
      }
    }

    const prevRemote = state.rcloneRemote;
    state.rcloneRemote = data.rclone_remote || "";
    state.remoteProvider = data.remote_provider || "Cloud";
    state.remoteProviderShort = data.remote_provider_short || "Cloud";
    state.rcloneConfigured = Boolean(data.rclone_configured);
    applyRemoteProviderLabels();
    if (ui.syncCatalogPrefs && prevRemote !== state.rcloneRemote) {
      ui.syncCatalogPrefs();
    }
    if (prevPreferredUrl !== nextPreferredUrl) {
      if (state.localItems.length && ui.renderLocalLibrary) ui.renderLocalLibrary();
      if (state.catalogItems.length && ui.renderCatalog) ui.renderCatalog();
    }
    const logoutBtn = $("#logout-btn");
    if (logoutBtn) {
      logoutBtn.classList.toggle("hidden", !data.auth_enabled);
    }
  } catch (err) {
    toast(`Health check failed: ${err.message}`, "error");
  }
}

export function syncBwLimitControls(rawValue) {
  const val = String(rawValue || "off").trim() || "off";
  const bwSelect = $("#bwlimit-select");
  const bwInput = $("#settings-bwlimit");
  const customWrap = $("#settings-bwlimit-custom-wrap");
  if (bwInput) bwInput.value = val;
  if (!bwSelect) return;
  const isPreset =
    val !== "custom" &&
    Array.from(bwSelect.options).some((opt) => opt.value === val);
  bwSelect.value = isPreset ? val : "custom";
  if (customWrap) customWrap.classList.toggle("hidden", isPreset);
}

export async function loadBwLimit() {
  try {
    const data = await api("/api/settings/bwlimit");
    syncBwLimitControls(data.bwlimit || "off");
  } catch (_) {
    // Protected API handler manages redirects cleanly.
  }
}

export async function loadAuthStatus() {
  try {
    const data = await api("/api/auth/status");
    const logoutBtn = $("#logout-btn");
    if (logoutBtn) {
      logoutBtn.classList.toggle("hidden", !data.auth_enabled);
      if (data.auth_enabled && data.username) {
        logoutBtn.title = `Signed in as ${data.username} (Sign out)`;
      }
    }
  } catch (_) {
    // Ignore transient errors; protected API calls handle 401 redirects.
  }
}

export function switchSettingsTab(tabName) {
  document.querySelectorAll(".settings-tab").forEach((el) => {
    el.classList.toggle("active", el.dataset.settingsTab === tabName);
  });
  document.querySelectorAll(".settings-section").forEach((el) => {
    el.classList.toggle("active", el.id === `settings-sec-${tabName}`);
  });
}

export function splitRemoteRoot(rawValue) {
  const val = String(rawValue || "").trim().replace(/\/+$/, "");
  const colonIdx = val.indexOf(":");
  if (colonIdx <= 0) return { remote: "", subpath: "" };
  const remote = val.slice(0, colonIdx + 1);
  const subpath = val.slice(colonIdx + 1);
  return { remote, subpath };
}

export function loadRemoteSubpathMap() {
  try {
    const raw = localStorage.getItem(RCLONE_SUBPATHS_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const out = {};
    for (const [k, v] of Object.entries(parsed)) {
      if (typeof k === "string" && k.includes(":") && typeof v === "string") {
        const prefix = `${k.split(":", 1)[0].trim()}:`;
        if (prefix !== ":") out[prefix] = v.trim().replace(/\/+$/, "");
      }
    }
    return out;
  } catch {
    return {};
  }
}

export function saveRemoteSubpathMap(map) {
  try {
    localStorage.setItem(RCLONE_SUBPATHS_KEY, JSON.stringify(map));
  } catch {
    // Ignore storage quota / privacy mode errors
  }
}

export function recordRemoteSubpath(rawValue) {
  const { remote, subpath } = splitRemoteRoot(rawValue);
  if (!remote) return loadRemoteSubpathMap();
  const map = loadRemoteSubpathMap();
  map[remote] = subpath;
  saveRemoteSubpathMap(map);
  return map;
}

export function initRemoteSubpathsFromSettings(data) {
  const serverMap =
    data && data.rclone_remote_subpaths && typeof data.rclone_remote_subpaths === "object"
      ? data.rclone_remote_subpaths
      : {};
  const merged = { ...serverMap, ...loadRemoteSubpathMap() };
  const saved = splitRemoteRoot(data?.rclone_remote || "");
  if (saved.remote) {
    merged[saved.remote] = saved.subpath;
  }
  saveRemoteSubpathMap(merged);
  return merged;
}

let settingsRcloneState = { configExists: false, remotes: [] };

export function syncRcloneOnboardingHints(rawValue = "") {
  const missingHint = $("#settings-rclone-missing-hint");
  const selectPrompt = $("#settings-rclone-select-prompt");
  const hasRemotes = Array.isArray(settingsRcloneState.remotes) && settingsRcloneState.remotes.length > 0;
  const hasRemoteValue = Boolean(String(rawValue || "").trim());

  if (missingHint) {
    missingHint.classList.toggle("hidden", Boolean(settingsRcloneState.configExists));
  }
  if (selectPrompt) {
    selectPrompt.classList.toggle(
      "hidden",
      !settingsRcloneState.configExists || !hasRemotes || hasRemoteValue
    );
  }
}

export function syncRemoteChipsActive(rawValue) {
  const row = $("#settings-remote-chips");
  if (!row) return;
  const { remote } = splitRemoteRoot(rawValue);
  row.querySelectorAll(".remote-chip").forEach((chip) => {
    chip.classList.toggle("active", Boolean(remote) && chip.dataset.remote === remote);
  });
}

export function clearRcloneFoldersResult() {
  const box = $("#settings-rclone-folders");
  if (!box) return;
  box.replaceChildren();
  box.className = "settings-rclone-folders hidden";
}

export function renderRemoteChips(remotes) {
  const row = $("#settings-remote-chips");
  if (!row) return;
  row.replaceChildren();
  if (!remotes || !remotes.length) {
    row.classList.add("hidden");
    return;
  }
  const label = document.createElement("span");
  label.className = "settings-hint";
  label.textContent = "Detected remotes:";
  row.appendChild(label);
  for (const r of remotes) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "remote-chip";
    chip.dataset.remote = r;
    chip.textContent = r;
    chip.addEventListener("click", () => {
      const input = $("#settings-rclone-remote");
      if (input) {
        const map = recordRemoteSubpath(input.value);
        const savedSubpath = map[r] || "";
        input.value = savedSubpath ? `${r}${savedSubpath}` : r;
        syncRemoteChipsActive(input.value);
        syncRcloneOnboardingHints(input.value);
        clearRcloneFoldersResult();
        input.focus();
      }
    });
    row.appendChild(chip);
  }
  row.classList.remove("hidden");
}

export async function openSettingsModal(initialTab = "connections") {
  try {
    const data = await api("/api/settings");
    switchSettingsTab(initialTab);

    const rcloneMsg = data.rclone_config_exists
      ? `rclone config found at ${data.rclone_config_path}`
      : `rclone.conf not found at ${data.rclone_config_path} — mount your /config volume and add rclone.conf`;
    $("#settings-rclone-status").textContent = rcloneMsg;
    settingsRcloneState = {
      configExists: Boolean(data.rclone_config_exists),
      remotes: Array.isArray(data.rclone_remotes) ? data.rclone_remotes : [],
    };
    initRemoteSubpathsFromSettings(data);
    renderRemoteChips(data.rclone_remotes || []);
    $("#settings-rclone-remote").value = data.rclone_remote || "";
    syncRemoteChipsActive(data.rclone_remote || "");
    syncRcloneOnboardingHints(data.rclone_remote || "");
    clearRcloneFoldersResult();
    const drawer = $("#rclone-config-drawer");
    if (drawer) {
      drawer.open = !data.rclone_config_exists;
    }
    const saveStatus = $("#rclone-cfg-save-status");
    if (saveStatus) {
      saveStatus.textContent = "";
      saveStatus.className = "settings-hint rclone-cfg-feedback hidden";
    }
    refreshRcloneConfigDrawer();
    $("#settings-local-root-note").textContent = `Local container mount root: ${data.local_library_root || "/media"}`;

    $("#settings-jf-status").textContent = data.jellyfin_status.authenticated
      ? `Connected: ${data.jellyfin_status.server_name || "Jellyfin"} v${data.jellyfin_status.version || "?"}`
      : `Status: ${data.jellyfin_status.error || "Not configured"}`;
    $("#settings-jellyfin-url").value = data.jellyfin_url || "";
    $("#settings-jellyfin-public-url").value = data.jellyfin_public_url || "";
    $("#settings-jellyfin-library-root").value = data.jellyfin_library_root || "/media";
    $("#settings-jellyfin-user-id").value = data.jellyfin_user_id || "";
    $("#settings-jf-key-badge").textContent = data.jellyfin_api_key_masked ? `(${data.jellyfin_api_key_masked})` : "(unset)";
    $("#settings-api-key").value = "";
    $("#settings-clear-jf-key").checked = false;

    $("#settings-tmdb-key-badge").textContent = data.tmdb_api_key_masked ? `(${data.tmdb_api_key_masked})` : "(unset)";
    $("#settings-tmdb-key").value = "";
    $("#settings-clear-tmdb-key").checked = false;

    $("#settings-leaving-collection").value = data.leaving_soon_collection || "Leaving Soon";
    $("#settings-leaving-days").value = data.leaving_soon_days ?? 14;
    $("#settings-watched-shorten").value = data.watched_auto_shorten_days ?? 0;
    $("#settings-min-free-gib").value = data.min_free_disk_gib ?? 20;
    $("#settings-auto-evict").checked = Boolean(data.auto_evict_on_low_disk);
    $("#settings-expiry-interval").value = data.expiry_check_interval_minutes ?? 60;
    $("#settings-max-jobs").value = data.max_concurrent_jobs ?? 2;
    $("#settings-catalog-ttl").value = data.catalog_cache_ttl_seconds ?? 600;
    syncBwLimitControls(data.rclone_bwlimit || "off");

    $("#settings-webhook-badge").textContent = data.webhook_url_masked ? `(${data.webhook_url_masked})` : "(unset)";
    $("#settings-webhook-url").value = "";
    $("#settings-clear-webhook").checked = false;
    $("#settings-tg-badge").textContent = data.telegram_bot_token_masked ? `(${data.telegram_bot_token_masked})` : "(unset)";
    $("#settings-tg-token").value = "";
    $("#settings-clear-tg-token").checked = false;
    $("#settings-tg-chat-id").value = data.telegram_chat_id || "";
    $("#settings-notif-status").textContent = "";

    $("#settings-auth-status").textContent = data.auth_enabled
      ? `Login protection is active (user: ${data.admin_username})`
      : "Login protection is currently disabled (open access).";
    $("#settings-auth-enabled").checked = Boolean(data.auth_enabled);
    $("#settings-admin-user").value = data.admin_username || "admin";
    $("#settings-new-password").value = "";
    $("#settings-confirm-password").value = "";

    $("#settings-modal").classList.remove("hidden");
  } catch (err) {
    toast(err.message, "error");
  }
}

export async function testRcloneFromSettings() {
  const btn = $("#settings-test-rclone-btn");
  const input = $("#settings-rclone-remote");
  const box = $("#settings-rclone-folders");
  const raw = (input?.value || "").trim().replace(/\/+$/, "");

  box.replaceChildren();
  if (!raw || !raw.includes(":")) {
    box.className = "settings-rclone-folders error";
    box.textContent = "Enter a valid remote root first (e.g. remote:Media).";
    toast(box.textContent, "error");
    return;
  }

  btn.disabled = true;
  btn.textContent = "Listing...";
  try {
    const res = await api("/api/settings/test-rclone", {
      method: "POST",
      body: JSON.stringify({ rclone_remote: raw }),
    });
    box.replaceChildren();
    if (!res.ok) {
      box.className = "settings-rclone-folders error";
      box.textContent = `Error: ${res.error || "Failed to list remote folders"}`;
      toast(res.error || "Failed to list remote folders", "error");
      return;
    }

    const folders = Array.isArray(res.folders) ? res.folders : [];
    box.className = "settings-rclone-folders ok";
    const summary = document.createElement("span");
    if (!folders.length) {
      summary.textContent = `${res.remote_root} reachable — no subdirectories found.`;
      box.appendChild(summary);
      toast(`${res.remote_root} reachable (0 folders)`);
      return;
    }

    const hasMovies = folders.includes("Movies");
    const hasShows = folders.includes("Shows");
    summary.textContent =
      hasMovies && hasShows
        ? `Found ${folders.length} folder(s) (Movies/ & Shows/ ready):`
        : `Found ${folders.length} folder(s):`;
    box.appendChild(summary);

    for (const folder of folders) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = `folder-chip${folder === "Movies" || folder === "Shows" ? " expected" : ""}`;
      chip.textContent = `${folder}/`;
      chip.title = `Use ${res.remote_root.endsWith(":") ? `${res.remote_root}${folder}` : `${res.remote_root}/${folder}`}`;
      chip.addEventListener("click", () => {
        if (!input) return;
        input.value = res.remote_root.endsWith(":")
          ? `${res.remote_root}${folder}`
          : `${res.remote_root}/${folder}`;
        recordRemoteSubpath(input.value);
        syncRemoteChipsActive(input.value);
        input.focus();
      });
      box.appendChild(chip);
    }
    toast(`Found ${folders.length} folder(s) under ${res.remote_root}`);
  } catch (err) {
    box.className = "settings-rclone-folders error";
    box.textContent = `Error: ${err.message}`;
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "Test / List Folders";
  }
}

export async function testJellyfinFromSettings() {
  const btn = $("#settings-test-jf-btn");
  const statusEl = $("#settings-jf-status");
  btn.disabled = true;
  btn.textContent = "Testing...";
  try {
    const res = await api("/api/settings/test-jellyfin", {
      method: "POST",
      body: JSON.stringify({
        jellyfin_url: $("#settings-jellyfin-url").value.trim(),
        jellyfin_api_key: $("#settings-api-key").value.trim() || null,
      }),
    });
    const jf = res.jellyfin_status || {};
    statusEl.textContent = jf.authenticated
      ? `Connected: ${jf.server_name || "Jellyfin"} v${jf.version || "?"}`
      : `Status: ${jf.error || "Connection failed"}`;
    toast(jf.authenticated ? "Jellyfin connection succeeded" : (jf.error || "Jellyfin test failed"), jf.authenticated ? "ok" : "error");
  } catch (err) {
    statusEl.textContent = `Status: ${err.message}`;
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "Test Jellyfin";
  }
}

export async function testNotificationFromSettings() {
  const btn = $("#settings-test-notif-btn");
  const statusEl = $("#settings-notif-status");
  btn.disabled = true;
  btn.textContent = "Sending...";
  try {
    const res = await api("/api/notifications/test", { method: "POST" });
    if (!res.configured) {
      statusEl.textContent = res.detail || "Save Webhook or Telegram settings first, then send a test.";
      toast(statusEl.textContent, "error");
    } else if (res.sent) {
      statusEl.textContent = "Test notification delivered.";
      toast("Test notification delivered");
    } else {
      statusEl.textContent = "Notification attempt failed — check container logs and saved URL/tokens.";
      toast(statusEl.textContent, "error");
    }
  } catch (err) {
    statusEl.textContent = err.message;
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "Send Test Notification";
  }
}

export async function saveSettings() {
  const newPwd = $("#settings-new-password").value;
  const confirmPwd = $("#settings-confirm-password").value;
  if (newPwd && newPwd !== confirmPwd) {
    toast("New password and confirmation do not match", "error");
    switchSettingsTab("auth");
    return;
  }

  const rcloneRemoteVal = $("#settings-rclone-remote").value.trim().replace(/\/+$/, "");
  const rcloneSubpathsMap = recordRemoteSubpath(rcloneRemoteVal);

  const payload = {
    rclone_remote: rcloneRemoteVal,
    rclone_remote_subpaths: rcloneSubpathsMap,
    jellyfin_url: $("#settings-jellyfin-url").value.trim(),
    jellyfin_public_url: $("#settings-jellyfin-public-url").value.trim(),
    jellyfin_library_root: $("#settings-jellyfin-library-root").value.trim(),
    jellyfin_user_id: $("#settings-jellyfin-user-id").value.trim(),
    jellyfin_api_key: $("#settings-api-key").value.trim() || null,
    clear_jellyfin_api_key: $("#settings-clear-jf-key").checked,
    tmdb_api_key: $("#settings-tmdb-key").value.trim() || null,
    clear_tmdb_api_key: $("#settings-clear-tmdb-key").checked,
    leaving_soon_collection: $("#settings-leaving-collection").value.trim(),
    leaving_soon_days: Number($("#settings-leaving-days").value || 14),
    watched_auto_shorten_days: Number($("#settings-watched-shorten").value || 0),
    min_free_disk_gib: Number($("#settings-min-free-gib").value || 0),
    auto_evict_on_low_disk: $("#settings-auto-evict").checked,
    expiry_check_interval_minutes: Number($("#settings-expiry-interval").value || 60),
    max_concurrent_jobs: Number($("#settings-max-jobs").value || 2),
    catalog_cache_ttl_seconds: Number($("#settings-catalog-ttl").value || 600),
    rclone_bwlimit:
      $("#bwlimit-select") && $("#bwlimit-select").value !== "custom"
        ? $("#bwlimit-select").value
        : $("#settings-bwlimit").value.trim() || "off",
    webhook_url: $("#settings-webhook-url").value.trim() || null,
    clear_webhook_url: $("#settings-clear-webhook").checked,
    telegram_bot_token: $("#settings-tg-token").value.trim() || null,
    clear_telegram_bot_token: $("#settings-clear-tg-token").checked,
    telegram_chat_id: $("#settings-tg-chat-id").value.trim(),
    auth_enabled: $("#settings-auth-enabled").checked,
    admin_username: $("#settings-admin-user").value.trim(),
    new_password: newPwd || null,
  };

  const btn = $("#settings-save-btn");
  btn.disabled = true;
  btn.textContent = "Saving...";
  try {
    const res = await api("/api/settings", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    toast("Settings saved to /config");
    $("#settings-modal").classList.add("hidden");
    if (res.jellyfin_status && !res.jellyfin_status.authenticated && payload.jellyfin_url) {
      toast(`Jellyfin: ${res.jellyfin_status.error || "Not authenticated"}`, "error");
    }
    await loadHealth();
    await Promise.all([loadBwLimit(), loadAuthStatus(), ui.loadCatalog(true), ui.loadLocalLibrary(true)]);
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "Save Settings";
  }
}

export async function refreshRcloneConfigDrawer() {
  const statusLine = $("#rclone-cfg-status-line");
  try {
    const data = await api("/api/settings/rclone-config/status");
    const remotes = Array.isArray(data.remotes) ? data.remotes : [];
    const existsLabel = data.exists ? "Exists" : "Missing";
    const writableLabel = data.writable ? "Writable" : "Read-only";
    const remotesLabel = remotes.length ? remotes.join(", ") : "none detected";
    if (statusLine) {
      statusLine.textContent = `${existsLabel} · ${data.path} · ${writableLabel} · Remotes: ${remotesLabel}`;
    }

    const rcloneStatus = $("#settings-rclone-status");
    if (rcloneStatus) {
      rcloneStatus.textContent = data.exists
        ? `rclone config found at ${data.path}`
        : `rclone.conf not found at ${data.path} — upload/paste one below or mount your /config volume`;
    }
    settingsRcloneState = {
      configExists: Boolean(data.exists),
      remotes,
    };
    renderRemoteChips(remotes);
    const currentRemote = ($("#settings-rclone-remote")?.value || "").trim();
    syncRemoteChipsActive(currentRemote);
    syncRcloneOnboardingHints(currentRemote);

    const providerSelect = $("#rclone-oauth-provider");
    if (providerSelect && Array.isArray(data.oauth_providers) && data.oauth_providers.length) {
      const prev = providerSelect.value;
      providerSelect.replaceChildren();
      for (const item of data.oauth_providers) {
        const id = typeof item === "string" ? item : item.id;
        const label = typeof item === "string" ? item : `${item.label} (${item.id})`;
        if (!id) continue;
        const opt = document.createElement("option");
        opt.value = id;
        opt.textContent = label;
        providerSelect.appendChild(opt);
      }
      if (prev && Array.from(providerSelect.options).some((o) => o.value === prev)) {
        providerSelect.value = prev;
      }
    }
    return data;
  } catch (err) {
    if (statusLine) {
      statusLine.textContent = `Failed to load rclone.conf status: ${err.message}`;
    }
    return null;
  }
}

export async function saveRcloneConfigText(rawContent = null) {
  const textarea = $("#rclone-cfg-textarea");
  const backupCheckbox = $("#rclone-cfg-backup");
  const saveBtn = $("#rclone-cfg-save-btn");
  const statusEl = $("#rclone-cfg-save-status");
  const content = rawContent !== null ? String(rawContent) : String(textarea?.value || "");
  const backup = backupCheckbox ? Boolean(backupCheckbox.checked) : true;

  const showFeedback = (msg, kind) => {
    if (!statusEl) return;
    statusEl.textContent = msg;
    statusEl.className = `settings-hint rclone-cfg-feedback ${kind}`;
  };

  if (!content.trim()) {
    showFeedback("Paste rclone.conf content or choose a .conf file first.", "error");
    toast("rclone.conf content is empty", "error");
    return null;
  }

  if (saveBtn) {
    saveBtn.disabled = true;
    saveBtn.textContent = "Saving...";
  }
  try {
    const res = await api("/api/settings/rclone-config/upload", {
      method: "POST",
      body: JSON.stringify({ content, backup }),
    });
    const remotes = Array.isArray(res.remotes) ? res.remotes : [];
    const backupNote = res.backup_path ? " (backup saved)" : "";
    const msg = `Saved ${res.path}${backupNote} — ${remotes.length} remote(s) detected.`;
    showFeedback(msg, "ok");
    toast(msg);
    if (textarea) textarea.value = "";
    const fileInput = $("#rclone-cfg-file");
    if (fileInput) fileInput.value = "";
    await refreshRcloneConfigDrawer();
    await loadHealth();
    return res;
  } catch (err) {
    showFeedback(err.message, "error");
    toast(err.message, "error");
    return null;
  } finally {
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.textContent = "Save / Upload";
    }
  }
}

export async function getRcloneOAuthCommand(providerOverride = null) {
  const select = $("#rclone-oauth-provider");
  const genBtn = $("#rclone-oauth-gen-btn");
  const resultBox = $("#rclone-oauth-result");
  const cmdEl = $("#rclone-oauth-cmd");
  const instructionsEl = $("#rclone-oauth-instructions");
  const provider = String(providerOverride || select?.value || "").trim().toLowerCase();

  if (!provider) {
    toast("Select an OAuth provider first", "error");
    return null;
  }

  if (genBtn) {
    genBtn.disabled = true;
    genBtn.textContent = "Generating...";
  }
  try {
    const res = await api("/api/settings/rclone-config/oauth/authorize-cmd", {
      method: "POST",
      body: JSON.stringify({ provider }),
    });
    if (cmdEl) cmdEl.textContent = res.command || "";
    if (instructionsEl) {
      instructionsEl.replaceChildren();
      const steps = Array.isArray(res.instructions)
        ? res.instructions
        : res.instructions
          ? [String(res.instructions)]
          : [];
      for (const step of steps) {
        const li = document.createElement("li");
        li.textContent = step;
        instructionsEl.appendChild(li);
      }
    }
    if (resultBox) resultBox.classList.remove("hidden");
    return res;
  } catch (err) {
    toast(err.message, "error");
    return null;
  } finally {
    if (genBtn) {
      genBtn.disabled = false;
      genBtn.textContent = "Generate authorize command";
    }
  }
}
