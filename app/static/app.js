function loadSavedSort(storageKey, allowed, fallback) {
  try {
    const val = window.localStorage.getItem(storageKey);
    if (val && allowed.includes(val)) return val;
  } catch (_) {
    // Ignore restricted storage environments.
  }
  return fallback;
}

function saveSort(storageKey, value) {
  try {
    window.localStorage.setItem(storageKey, value);
  } catch (_) {
    // Ignore restricted storage environments.
  }
}

const SORT_STORAGE_KEYS = {
  catalog: "drivearr_sort_catalog",
  local: "drivearr_sort_local",
};

const state = {
  activeTab: "local",
  rcloneRemote: "",
  rcloneConfigured: false,
  catalogType: "all",
  catalogStatus: "all",
  catalogQuery: "",
  catalogSort: loadSavedSort(SORT_STORAGE_KEYS.catalog, ["title_asc", "size_desc", "size_asc"], "title_asc"),
  localType: "all",
  localStatus: "all",
  localQuery: "",
  localSort: loadSavedSort(SORT_STORAGE_KEYS.local, ["title_asc", "expiry_asc", "size_desc", "size_asc"], "title_asc"),
  activityLevel: "all",
  activityType: "all",
  activityQuery: "",
  showHistory: false,
  catalogItems: [],
  rotationItems: [],
  localItems: [],
  activityItems: [],
  visibleItems: { catalog: [], local: [] },
  selectedKeys: new Set(),
  ttlTarget: null,
  ttlMode: "30",
  expiryTarget: null,
  expiryMode: "days",
  exportTarget: null,
  exportPostAction: "keep_local",
  exportTtlMode: "30",
  exportReplaceMode: "replace",
  removeTargetId: null,
  removeMode: "remove",
  pollTimer: null,
  pollInFlight: false,
  trackedJobIds: [],
  trackedJobStatuses: {},
  trackedExportIds: [],
  trackedExportStatuses: {},
};

const $ = (sel) => document.querySelector(sel);

function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let idx = 0;
  let val = Number(bytes);
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  const decimals = idx === 0 ? 0 : 1;
  return `${val.toFixed(decimals)} ${units[idx]}`;
}

function formatSpeed(bps) {
  if (!bps || bps <= 0) return "0 B/s";
  return `${formatBytes(bps)}/s`;
}

function formatEta(seconds) {
  if (seconds === null || seconds === undefined || seconds < 0) return "--";
  const total = Math.round(seconds);
  if (total < 60) return `${total}s`;
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  if (mins < 60) return `${mins}m ${String(secs).padStart(2, "0")}s`;
  const hrs = Math.floor(mins / 60);
  const remMins = mins % 60;
  return `${hrs}h ${String(remMins).padStart(2, "0")}m`;
}

function formatProgressLine(p) {
  if (!p) return "Starting rclone copy...";
  const done = formatBytes(p.bytes_transferred || 0);
  const total = formatBytes(p.total_bytes || 0);
  const pct = Number(p.percent || 0).toFixed(0);
  const spd = formatSpeed(p.speed_bps || 0);
  const eta = formatEta(p.eta_seconds);
  return `${done} / ${total} · ${pct}% · ${spd} · ETA ${eta}`;
}

function formatDate(iso) {
  if (!iso) return "No expiry";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return dt.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

function formatCountdown(item) {
  if (item.pinned) return "Expiry Paused";
  if (item.days_remaining === null || item.days_remaining === undefined) return "No expiry";
  const days = item.days_remaining;
  if (days <= 0) return "Expired";
  if (days < 1) {
    const hours = Math.max(1, Math.round(days * 24));
    return `${hours}h left`;
  }
  return `${Math.ceil(days)}d left`;
}

function toast(message, kind = "ok") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  $("#toast-container").appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (resp.status === 401) {
    window.location.href = "/login";
    throw new Error("Authentication required");
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || `Request failed (${resp.status})`);
  }
  return data;
}

function makeBadge(text, cls = "") {
  const span = document.createElement("span");
  span.className = `badge ${cls}`.trim();
  span.textContent = text;
  return span;
}

function makeButton(label, cls, onClick) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = `btn ${cls}`;
  btn.textContent = label;
  btn.addEventListener("click", onClick);
  return btn;
}

function createPosterThumb(posterUrl, mediaType, title) {
  const box = document.createElement("div");
  box.className = "poster-box";

  const showFallback = () => {
    const fb = document.createElement("span");
    fb.className = "poster-fallback";
    fb.textContent = mediaType === "tv" ? "TV" : "MOV";
    box.replaceChildren(fb);
  };

  if (posterUrl) {
    const img = document.createElement("img");
    img.className = "poster-thumb";
    img.loading = "lazy";
    img.decoding = "async";
    img.alt = title || "";
    img.src = posterUrl;
    img.addEventListener("error", showFallback, { once: true });
    box.appendChild(img);
  } else {
    showFallback();
  }
  return box;
}

function appendTitleAndYear(titleRow, title, year) {
  const titleEl = document.createElement("span");
  titleEl.className = "item-title";
  titleEl.textContent = title;
  titleRow.appendChild(titleEl);

  if (year && !String(title || "").includes(String(year))) {
    const yearEl = document.createElement("span");
    yearEl.className = "item-year";
    yearEl.textContent = `(${year})`;
    titleRow.appendChild(yearEl);
  }
}

function setEmptyState(container, message) {
  const el = document.createElement("div");
  el.className = "empty-state";
  el.textContent = message;
  container.replaceChildren(el);
}

async function loadHealth() {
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
      diskLabel.textContent = `${free} free / ${total} · Low (<${data.disk.min_free_gib} GiB)`;
    } else if (isLow) {
      diskPill.classList.add("warn");
      diskLabel.textContent = `${free} free / ${total} · Low (<${data.disk.min_free_gib} GiB)`;
    } else {
      diskLabel.textContent = `${free} free / ${total}`;
    }
    if (minFreeBytes > 0) {
      diskPill.title = `${data.disk.path} (min free guard: ${data.disk.min_free_gib} GiB)`;
    }
    $("#disk-bar-fill").style.width = `${pct}%`;

    const jfPill = $("#jellyfin-pill");
    const warning = $("#jellyfin-warning");
    jfPill.classList.remove("ok", "warn");
    if (data.jellyfin.authenticated) {
      jfPill.classList.add("ok");
      $("#jellyfin-label").textContent = `Jellyfin (${data.jellyfin.server_name || "Connected"})`;
      warning.classList.add("hidden");
    } else if (data.jellyfin.authenticated === null && data.jellyfin.configured) {
      $("#jellyfin-label").textContent = "Jellyfin Configured";
      warning.classList.add("hidden");
    } else {
      jfPill.classList.add("warn");
      $("#jellyfin-label").textContent = data.jellyfin.configured ? "Jellyfin Auth Error" : "Jellyfin Setup";
      warning.classList.remove("hidden");
    }

    state.rcloneRemote = data.rclone_remote || "";
    state.rcloneConfigured = Boolean(data.rclone_configured);
    const subtitle = $("#header-subtitle");
    if (subtitle) {
      subtitle.textContent = `${state.rcloneRemote || "No remote configured"} → Jellyfin library rotation`;
    }
    const logoutBtn = $("#logout-btn");
    if (logoutBtn) {
      logoutBtn.classList.toggle("hidden", !data.auth_enabled);
    }
  } catch (err) {
    toast(`Health check failed: ${err.message}`, "error");
  }
}

async function loadCatalog(forceRefresh = false) {
  const list = $("#catalog-list");
  if (!state.catalogItems.length || forceRefresh) {
    setEmptyState(list, "Loading Drive catalog...");
  }
  try {
    const params = new URLSearchParams({
      media_type: state.catalogType,
      q: state.catalogQuery,
      refresh: forceRefresh ? "true" : "false",
    });
    const data = await api(`/api/catalog?${params.toString()}`);
    state.catalogItems = data.items || [];
    renderCatalog();
  } catch (err) {
    if (!state.catalogItems.length) {
      setEmptyState(list, `Failed to load catalog: ${err.message}`);
    } else {
      toast(`Catalog refresh failed: ${err.message}`, "error");
    }
  }
}

function hashCardId(prefix, key) {
  let hash = 0;
  for (let i = 0; i < key.length; i += 1) {
    hash = ((hash << 5) - hash + key.charCodeAt(i)) | 0;
  }
  return `${prefix}-${Math.abs(hash).toString(36)}`;
}

function catalogCardId(remotePath) {
  return hashCardId("catalog-card", remotePath);
}

function localCardId(localPath) {
  return hashCardId("local-card", localPath);
}

function createProgressBox(progress, isVisible) {
  const wrap = document.createElement("div");
  wrap.className = isVisible ? "progress-wrap" : "progress-wrap hidden";
  wrap.dataset.role = "progress-wrap";

  const track = document.createElement("div");
  track.className = "progress-track";
  const fill = document.createElement("div");
  fill.className = "progress-fill";
  fill.dataset.role = "progress-fill";
  const pct = progress ? Math.min(100, Math.max(0, Number(progress.percent || 0))) : 0;
  fill.style.width = `${pct}%`;
  track.appendChild(fill);

  const statsEl = document.createElement("div");
  statsEl.className = "progress-stats";
  statsEl.dataset.role = "progress-stats";
  statsEl.textContent = isVisible ? formatProgressLine(progress) : "";

  wrap.appendChild(track);
  wrap.appendChild(statsEl);
  return wrap;
}

function sortTitleKey(item) {
  return String(item.metadata_title || item.display_title || item.title || item.folder_name || "").toLowerCase();
}

function rotationExpiryRank(item) {
  const rot = item && item.rotation ? item.rotation : item;
  if (!rot || !rot.status) return [3, 0];
  if (rot.status === "active") {
    if (!rot.pinned && rot.expires_at) {
      const ts = Date.parse(rot.expires_at);
      if (!Number.isNaN(ts)) return [0, ts];
    }
    if (rot.pinned) return [2, Number.MAX_SAFE_INTEGER];
    return [1, 0];
  }
  if (["queued", "importing", "removing"].includes(rot.status)) {
    return [1, rot.id || 0];
  }
  if (["removed", "failed", "cancelled"].includes(rot.status)) {
    return [4, -(rot.id || 0)];
  }
  return [3, 0];
}

function sortItems(items, sortMode) {
  return [...items].sort((a, b) => {
    if (sortMode === "size_desc") {
      const diff = Number(b.size_bytes || 0) - Number(a.size_bytes || 0);
      return diff !== 0 ? diff : sortTitleKey(a).localeCompare(sortTitleKey(b));
    }
    if (sortMode === "size_asc") {
      const diff = Number(a.size_bytes || 0) - Number(b.size_bytes || 0);
      return diff !== 0 ? diff : sortTitleKey(a).localeCompare(sortTitleKey(b));
    }
    if (sortMode === "expiry_asc") {
      const [rankA, keyA] = rotationExpiryRank(a);
      const [rankB, keyB] = rotationExpiryRank(b);
      if (rankA !== rankB) return rankA - rankB;
      if (keyA !== keyB) return keyA - keyB;
    }
    return sortTitleKey(a).localeCompare(sortTitleKey(b));
  });
}

function createCardCheckbox(key, card, labelText) {
  const wrap = document.createElement("label");
  wrap.className = "card-select-wrap";
  wrap.title = `Select ${labelText}`;

  const cb = document.createElement("input");
  cb.type = "checkbox";
  cb.className = "card-select-checkbox";
  cb.dataset.selectKey = key;
  cb.setAttribute("aria-label", `Select ${labelText}`);
  cb.checked = state.selectedKeys.has(key);
  card.classList.toggle("selected", cb.checked);

  cb.addEventListener("change", () => {
    if (cb.checked) {
      state.selectedKeys.add(key);
    } else {
      state.selectedKeys.delete(key);
    }
    card.classList.toggle("selected", cb.checked);
    updateBulkBar();
  });

  wrap.appendChild(cb);
  return wrap;
}

function renderCatalog() {
  const list = $("#catalog-list");
  list.innerHTML = "";

  const filtered = sortItems(
    state.catalogItems.filter((item) => {
      if (state.catalogStatus === "all") return true;
      if (state.catalogStatus === "local") {
        return item.local_status === "unmanaged_exact" || item.local_status === "unmanaged_similar";
      }
      return item.local_status === state.catalogStatus;
    }),
    state.catalogSort
  );
  state.visibleItems.catalog = filtered;

  $("#catalog-tab-count").textContent = String(state.catalogItems.length);

  if (!filtered.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    if (!state.rcloneRemote) {
      empty.textContent = "rclone remote is not configured yet. Click Settings -> Connections to configure your remote storage.";
    } else {
      empty.textContent = `No matching titles found in ${state.rcloneRemote}.`;
    }
    list.appendChild(empty);
    updateBulkBar();
    scheduleScrollNavUpdate();
    return;
  }

  for (const item of filtered) {
    const card = document.createElement("div");
    card.className = "item-card";
    card.id = catalogCardId(item.remote_path);
    card.dataset.path = item.remote_path;

    const main = document.createElement("div");
    main.className = "item-main";

    const titleRow = document.createElement("div");
    titleRow.className = "item-title-row";

    appendTitleAndYear(titleRow, item.display_title, item.production_year);

    titleRow.appendChild(
      makeBadge(item.media_type === "movie" ? "Movie" : "TV Show", item.media_type === "movie" ? "badge-movie" : "badge-tv")
    );

    if (item.size_bytes > 0) {
      titleRow.appendChild(makeBadge(formatBytes(item.size_bytes), "badge-size"));
    } else if (item.file_count === 0) {
      titleRow.appendChild(makeBadge("Empty (0 B)", "badge-warn"));
    }
    if (item.duplicate_count > 1) {
      const dupBadge = makeBadge(`${item.duplicate_count} copies on Drive`, "badge-warn");
      if (item.duplicate_siblings && item.duplicate_siblings.length) {
        dupBadge.title = `Other copies on Drive: ${item.duplicate_siblings
          .map((s) => `${s.folder_name} (${formatBytes(s.size_bytes)}, ${s.file_count} files)`)
          .join("; ")}`;
      }
      titleRow.appendChild(dupBadge);
    }
    if (item.quality_tag) {
      titleRow.appendChild(makeBadge(item.quality_tag, "badge-quality"));
    }
    if (item.file_count > 0 && item.has_video === false) {
      titleRow.appendChild(makeBadge("No Video", "badge-warn"));
    }

    const statusBadge = makeBadge("", "badge-local");
    statusBadge.dataset.role = "catalog-status-badge";
    if (item.local_status === "managed" && item.rotation) {
      card.dataset.catalogRotationId = String(item.rotation.id);
      if (item.rotation.status === "queued") {
        statusBadge.className = "badge badge-queued";
        statusBadge.textContent = "Queued";
      } else if (item.rotation.status === "importing") {
        const pct = item.rotation.progress ? `${Number(item.rotation.progress.percent || 0).toFixed(0)}%` : "";
        statusBadge.className = "badge badge-importing";
        statusBadge.textContent = pct ? `Importing · ${pct}` : "Importing";
      } else if (item.rotation.pinned) {
        statusBadge.className = "badge badge-pinned";
        statusBadge.textContent = "In Rotation · Expiry Paused";
      } else {
        const cls = item.rotation.leaving_soon ? "badge-warn" : "badge-active";
        statusBadge.className = `badge ${cls}`;
        statusBadge.textContent = `In Rotation · ${formatCountdown(item.rotation)}`;
      }
    } else if (item.local_status === "unmanaged_exact") {
      statusBadge.className = "badge badge-local";
      statusBadge.textContent = "Already Local";
    } else if (item.local_status === "unmanaged_similar") {
      statusBadge.className = "badge badge-local";
      statusBadge.textContent = "Similar Local Match";
    } else {
      statusBadge.classList.add("hidden");
    }
    titleRow.appendChild(statusBadge);

    main.appendChild(titleRow);

    const sub = document.createElement("div");
    sub.className = "item-sub";
    let subText = item.folder_name;
    if (item.file_count > 0) {
      subText += ` · ${item.file_count} file${item.file_count === 1 ? "" : "s"}`;
    }
    if (item.matched_local_folders && item.matched_local_folders.length) {
      subText += ` · Local: ${item.matched_local_folders.join(", ")}`;
    }
    sub.textContent = subText;
    main.appendChild(sub);

    if (item.overview) {
      const ov = document.createElement("div");
      ov.className = "item-overview";
      ov.textContent = item.overview;
      main.appendChild(ov);
    }

    const isImporting = Boolean(
      item.rotation && (item.rotation.status === "queued" || item.rotation.status === "importing")
    );
    main.appendChild(createProgressBox(item.rotation ? item.rotation.progress : null, isImporting));
    if (item.rotation && item.rotation.status === "queued") {
      const catStats = main.querySelector('[data-role="progress-stats"]');
      if (catStats) catStats.textContent = item.rotation.progress_text || "Queued (waiting for transfer slot)...";
    }

    const actions = document.createElement("div");
    actions.className = "item-actions";
    actions.dataset.role = "catalog-actions";

    if (item.local_status === "managed") {
      if (item.rotation && item.rotation.status === "active") {
        actions.appendChild(
          makeButton("Manage", "btn-secondary btn-sm", () => openExpiryModal(item.rotation))
        );
      } else {
        actions.appendChild(
          makeButton("Manage", "btn-secondary btn-sm", () => switchTab("local"))
        );
      }
      if (isImporting) {
        actions.appendChild(
          makeButton("Cancel", "btn-danger btn-sm", () => cancelJob("rotation", item.rotation.id))
        );
      }
    } else if (item.local_status === "unmanaged_exact") {
      actions.appendChild(
        makeButton("Add to Rotation", "btn-secondary btn-sm", () =>
          openTtlModal({ mode: "adopt", item, localFolderName: item.matched_local_folders[0] })
        )
      );
    } else if (item.local_status === "unmanaged_similar") {
      actions.appendChild(
        makeButton("Adopt Local", "btn-secondary btn-sm", () =>
          openTtlModal({ mode: "adopt", item, localFolderName: item.matched_local_folders[0] })
        )
      );
      actions.appendChild(
        makeButton("Import", "btn-primary btn-sm", () => openTtlModal({ mode: "import", item }))
      );
    } else {
      actions.appendChild(
        makeButton("Import", "btn-primary btn-sm", () => openTtlModal({ mode: "import", item }))
      );
    }
    if (!isImporting) {
      const refreshMetaBtn = makeButton("Refresh Metadata", "btn-outline btn-sm", (e) => {
        e.preventDefault();
        e.stopPropagation();
        refreshItemMetadata(item, refreshMetaBtn);
      });
      refreshMetaBtn.type = "button";
      refreshMetaBtn.title = `Refresh TMDB metadata & poster for "${item.folder_name}"`;
      actions.appendChild(refreshMetaBtn);

      const renameBtn = makeButton("Rename", "btn-outline btn-sm", (e) => {
        e.preventDefault();
        e.stopPropagation();
        renameCatalogFolder(item, renameBtn);
      });
      renameBtn.type = "button";
      renameBtn.title = `Rename "${item.folder_name}" on Google Drive`;
      actions.appendChild(renameBtn);

      const deleteBtn = makeButton("Delete", "btn-danger btn-sm", (e) => {
        e.preventDefault();
        e.stopPropagation();
        deleteCatalogFolder(item, deleteBtn);
      });
      deleteBtn.type = "button";
      deleteBtn.title = `Permanently delete "${item.folder_name}" from Google Drive`;
      actions.appendChild(deleteBtn);
    }

    card.appendChild(createCardCheckbox(item.remote_path, card, item.display_title));
    card.appendChild(createPosterThumb(item.poster_url, item.media_type, item.display_title));
    card.appendChild(main);
    card.appendChild(actions);
    list.appendChild(card);
  }
  updateBulkBar();
  scheduleScrollNavUpdate();
}

async function loadRotations() {
  try {
    const params = new URLSearchParams({
      include_history: state.showHistory ? "true" : "false",
    });
    const data = await api(`/api/rotations?${params.toString()}`);
    state.rotationItems = data.items || [];
    renderRotations();
    syncPolling();
  } catch (err) {
    toast(`Failed to load rotations: ${err.message}`, "error");
  }
}

function updateLocalSummaryBar() {
  const summaryEl = $("#local-summary-text");
  if (!summaryEl) return;
  const activeItems = state.rotationItems.filter((r) =>
    ["queued", "importing", "active", "removing"].includes(r.status)
  );
  const totalBytes = activeItems.reduce((sum, r) => sum + (r.size_bytes || 0), 0);
  const leavingCount = activeItems.filter((r) => r.leaving_soon && !r.pinned).length;
  const pausedCount = activeItems.filter((r) => r.pinned && r.status === "active").length;

  const parts = [
    `${activeItems.length} in rotation`,
    `${formatBytes(totalBytes)} rotated`,
    `${leavingCount} leaving soon`,
  ];
  if (pausedCount > 0) {
    parts.push(`${pausedCount} expiry paused`);
  }
  summaryEl.textContent = parts.join(" · ");
}

function renderRotations() {
  updateLocalSummaryBar();
  renderLocalLibrary();
}

function patchJobDom(job) {
  const p = job.progress || {};
  const pct = Math.min(100, Math.max(0, Number(p.percent || 0)));
  const progressLine = formatProgressLine(job.progress);

  const rotCard = document.querySelector(`[data-rotation-id="${job.id}"]`);
  if (rotCard) {
    const fill = rotCard.querySelector('[data-role="progress-fill"]');
    if (fill) fill.style.width = `${pct}%`;

    const statsEl = rotCard.querySelector('[data-role="progress-stats"]');
    if (statsEl) statsEl.textContent = progressLine;

    const sizeBadge = rotCard.querySelector('[data-role="size-badge"]');
    if (sizeBadge && job.size_bytes > 0) {
      sizeBadge.textContent = formatBytes(job.size_bytes);
      sizeBadge.classList.remove("hidden");
    }

    const statusBadge = rotCard.querySelector('[data-role="status-badge"]');
    if (statusBadge) {
      statusBadge.className = job.status === "queued" ? "badge badge-queued" : "badge badge-importing";
      statusBadge.textContent =
        job.status === "queued" ? "Queued" : job.status === "importing" ? "Importing" : "Removing";
    }

    const existing = state.rotationItems.find((r) => r.id === job.id);
    if (existing) {
      existing.status = job.status;
      existing.size_bytes = job.size_bytes;
      existing.progress_text = job.progress_text;
      existing.progress = job.progress;
      const sub = rotCard.querySelector('[data-role="sub-meta"]');
      if (sub) {
        sub.textContent = [existing.folder_name, existing.progress_text].filter(Boolean).join(" · ");
      }
    }
  }

  let catCard = document.querySelector(`[data-catalog-rotation-id="${job.id}"]`);
  if (!catCard && job.remote_path) {
    catCard = document.getElementById(catalogCardId(job.remote_path));
    if (catCard) catCard.dataset.catalogRotationId = String(job.id);
  }
  if (catCard) {
    const catBadge = catCard.querySelector('[data-role="catalog-status-badge"]');
    if (catBadge) {
      catBadge.classList.remove("hidden", "badge-local", "badge-active", "badge-warn", "badge-pinned");
      catBadge.classList.add("badge-importing");
      if (job.status === "importing") {
        const pctText = job.progress ? `${Number(job.progress.percent || 0).toFixed(0)}%` : "";
        catBadge.textContent = pctText ? `Importing · ${pctText}` : "Importing";
      } else {
        catBadge.textContent = "Removing";
      }
    }

    const catProgressWrap = catCard.querySelector('[data-role="progress-wrap"]');
    if (catProgressWrap) {
      catProgressWrap.classList.toggle("hidden", job.status !== "importing");
    }
    const catFill = catCard.querySelector('[data-role="progress-fill"]');
    if (catFill) catFill.style.width = `${pct}%`;

    const catStats = catCard.querySelector('[data-role="progress-stats"]');
    if (catStats) catStats.textContent = progressLine;
  }
}

async function loadLocalLibrary(forceRefresh = false) {
  const list = $("#local-list");
  if (!state.localItems.length || forceRefresh) {
    setEmptyState(list, "Scanning local library & comparing with Drive...");
  }
  try {
    const params = new URLSearchParams({
      media_type: state.localType,
      q: state.localQuery,
      refresh: forceRefresh ? "true" : "false",
    });
    const data = await api(`/api/local-library?${params.toString()}`);
    state.localItems = data.items || [];
    updateLocalSummaryBar();
    renderLocalLibrary();
    syncPolling();
  } catch (err) {
    if (!state.localItems.length) {
      setEmptyState(list, `Failed to scan local library: ${err.message}`);
    } else {
      toast(`Local library refresh failed: ${err.message}`, "error");
    }
  }
}

function buildUnifiedLocalItems() {
  const rotByLocal = new Map();
  for (const r of state.rotationItems) {
    if (!rotByLocal.has(r.local_path)) {
      rotByLocal.set(r.local_path, r);
    }
  }

  const unified = [];
  const seenLocalPaths = new Set();

  for (const item of state.localItems) {
    seenLocalPaths.add(item.local_path);
    const liveRot = rotByLocal.get(item.local_path);
    const resolvedRot =
      liveRot && ["queued", "importing", "active", "removing"].includes(liveRot.status)
        ? liveRot
        : item.rotation;
    unified.push({
      ...item,
      poster_url: item.poster_url || (resolvedRot ? resolvedRot.poster_url : null),
      overview: item.overview || (resolvedRot ? resolvedRot.overview : null),
      rotation: resolvedRot || null,
      _fromRotationOnly: false,
    });
  }

  const qLower = state.localQuery.trim().toLowerCase();
  for (const rot of state.rotationItems) {
    if (seenLocalPaths.has(rot.local_path)) continue;
    const isBusyOrActive = ["queued", "importing", "active", "removing"].includes(rot.status);
    const isHistory = ["removed", "failed", "cancelled"].includes(rot.status);
    if (!isBusyOrActive && !(state.showHistory && isHistory)) continue;
    if (state.localType !== "all" && rot.media_type !== state.localType) continue;
    const title = rot.metadata_title || rot.title || rot.folder_name || "";
    if (
      qLower &&
      !title.toLowerCase().includes(qLower) &&
      !String(rot.folder_name || "").toLowerCase().includes(qLower)
    ) {
      continue;
    }
    unified.push({
      media_type: rot.media_type,
      folder_name: rot.folder_name,
      display_title: title,
      production_year: rot.production_year,
      local_path: rot.local_path,
      size_bytes: rot.size_bytes || 0,
      video_count: rot.local_summary ? rot.local_summary.video_count : 0,
      subtitle_count: rot.local_summary ? rot.local_summary.subtitle_count : 0,
      artwork_count: rot.local_summary ? rot.local_summary.artwork_count : 0,
      nfo_count: rot.local_summary ? rot.local_summary.nfo_count : 0,
      has_partial: false,
      quality_tag: null,
      drive_status: "on_drive_exact",
      matched_drive_folders: [rot.folder_name],
      drive_matches: [],
      rotation: rot,
      export_job: null,
      overview: rot.overview,
      poster_url: rot.poster_url,
      _fromRotationOnly: true,
    });
  }

  return unified;
}

function renderLocalLibrary() {
  const list = $("#local-list");
  list.innerHTML = "";
  updateLocalSummaryBar();

  const unified = buildUnifiedLocalItems();
  const filtered = sortItems(
    unified.filter((item) => {
      const rot = item.rotation;
      if (state.localStatus === "all") return true;
      if (state.localStatus === "in_rotation") {
        return Boolean(rot && ["queued", "importing", "active", "removing"].includes(rot.status));
      }
      if (state.localStatus === "leaving_soon") {
        return Boolean(rot && rot.status === "active" && rot.leaving_soon && !rot.pinned);
      }
      if (state.localStatus === "expiry_paused") {
        return Boolean(rot && rot.status === "active" && rot.pinned);
      }
      if (state.localStatus === "local_only") {
        return !rot && item.drive_status === "local_only";
      }
      if (state.localStatus === "backed_up") {
        return (
          Boolean(rot) ||
          item.drive_status === "on_drive_exact" ||
          item.drive_status === "on_drive_similar"
        );
      }
      return item.drive_status === state.localStatus;
    }),
    state.localSort
  );
  state.visibleItems.local = filtered;

  $("#local-tab-count").textContent = String(unified.length);

  if (!filtered.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "No matching local titles found.";
    list.appendChild(empty);
    updateBulkBar();
    scheduleScrollNavUpdate();
    return;
  }

  for (const item of filtered) {
    const card = document.createElement("div");
    card.className = "item-card";
    card.id = localCardId(item.local_path || `rot-${item.rotation ? item.rotation.id : item.folder_name}`);
    card.dataset.localPath = item.local_path;

    const rot = item.rotation;
    const exp = item.export_job;
    const isQueuedExport = Boolean(exp && exp.status === "queued");
    const isExporting = Boolean(exp && exp.status === "exporting");
    const isBusyExport = isQueuedExport || isExporting;
    const isRetryableExport = Boolean(exp && (exp.status === "failed" || exp.status === "cancelled"));
    const isBusyRot = Boolean(rot && (rot.status === "queued" || rot.status === "importing"));
    if (rot) {
      card.dataset.rotationId = String(rot.id);
    }
    if (exp) {
      card.dataset.exportId = String(exp.id);
    }

    const main = document.createElement("div");
    main.className = "item-main";

    const titleRow = document.createElement("div");
    titleRow.className = "item-title-row";

    appendTitleAndYear(titleRow, item.display_title, item.production_year);

    if (item.size_bytes > 0) {
      const sizeBadge = makeBadge(formatBytes(item.size_bytes), "badge-size");
      sizeBadge.dataset.role = "size-badge";
      titleRow.appendChild(sizeBadge);
    }
    if (item.quality_tag) {
      titleRow.appendChild(makeBadge(item.quality_tag, "badge-quality"));
    }

    const driveBadge = makeBadge("", "badge-local");
    driveBadge.dataset.role = "local-drive-badge";
    if (isQueuedExport) {
      driveBadge.className = "badge badge-queued";
      driveBadge.textContent = "Queued";
    } else if (isExporting) {
      const pct = exp.progress ? `${Number(exp.progress.percent || 0).toFixed(0)}%` : "";
      driveBadge.className = "badge badge-importing";
      driveBadge.textContent = pct ? `Exporting · ${pct}` : "Exporting";
    } else if (rot) {
      driveBadge.dataset.role = "status-badge";
      if (rot.status === "queued") {
        driveBadge.className = "badge badge-queued";
        driveBadge.textContent = "Queued";
      } else if (rot.status === "importing" || rot.status === "removing") {
        driveBadge.className = "badge badge-importing";
        driveBadge.textContent = rot.status === "importing" ? "Importing" : "Removing";
      } else if (rot.status === "removed") {
        driveBadge.className = "badge badge-local";
        driveBadge.textContent = "Removed";
      } else if (rot.status === "cancelled") {
        driveBadge.className = "badge badge-warn";
        driveBadge.textContent = "Cancelled";
      } else if (rot.status === "failed") {
        driveBadge.className = "badge badge-danger";
        driveBadge.textContent = "Failed";
      } else if (rot.pinned) {
        driveBadge.className = "badge badge-pinned";
        driveBadge.textContent = "Expiry Paused";
      } else if (rot.is_expired) {
        driveBadge.className = "badge badge-danger";
        driveBadge.textContent = "Expired · Pending Removal";
      } else if (rot.leaving_soon) {
        driveBadge.className = "badge badge-warn";
        driveBadge.textContent = `Leaving Soon · ${formatCountdown(rot)}`;
      } else {
        driveBadge.className = "badge badge-active";
        driveBadge.textContent = formatCountdown(rot);
      }
      if (rot.status === "active") {
        driveBadge.classList.add("badge-clickable");
        driveBadge.title = "Click to manage expiration and actions";
        driveBadge.addEventListener("click", () => openExpiryModal(rot));
      }
    } else if (item.drive_status === "on_drive_exact") {
      driveBadge.className = "badge badge-active";
      driveBadge.textContent = "Backed Up · Kept Local";
    } else if (item.drive_status === "on_drive_similar") {
      driveBadge.className = "badge badge-warn";
      driveBadge.textContent = "Similar on Drive";
    } else {
      driveBadge.className = "badge badge-local";
      driveBadge.textContent = "Local Only";
    }
    titleRow.appendChild(driveBadge);

    if (rot && rot.played) {
      const watchedBadge = makeBadge("Watched", "badge-watched");
      watchedBadge.title = rot.last_played_at
        ? `Watched on ${formatDate(rot.last_played_at)}`
        : "Watched in Jellyfin";
      titleRow.appendChild(watchedBadge);
    }

    main.appendChild(titleRow);

    const sub = document.createElement("div");
    sub.className = "item-sub";
    sub.dataset.role = "sub-meta";
    const parts = [item.folder_name];
    const assets = [];
    if (item.video_count) assets.push(`${item.video_count} video`);
    if (item.subtitle_count) assets.push(`${item.subtitle_count} sub`);
    if (item.artwork_count) assets.push(`${item.artwork_count} art`);
    if (item.nfo_count) assets.push(`${item.nfo_count} nfo`);
    if (assets.length) parts.push(assets.join(" · "));
    const isPresentOnDisk = !item._fromRotationOnly;
    if (rot) {
      if (!rot.pinned && rot.expires_at && rot.status === "active") {
        parts.push(`Expires ${formatDate(rot.expires_at)}`);
      }
      if (
        (["queued", "importing", "removing"].includes(rot.status) ||
          (!isPresentOnDisk && rot.status === "cancelled")) &&
        rot.progress_text
      ) {
        parts.push(rot.progress_text);
      }
    } else if (item.matched_drive_folders && item.matched_drive_folders.length) {
      parts.push(`Drive: ${item.matched_drive_folders.join(", ")}`);
    }
    if (exp && (exp.status === "completed" || exp.status === "cancelled") && exp.progress_text) {
      const isStaleDeletedOrExpired =
        isPresentOnDisk &&
        (exp.post_action === "delete_local" ||
          /\b(deleted locally|removed|expired)\b/i.test(exp.progress_text));
      if (!isStaleDeletedOrExpired) {
        parts.push(exp.progress_text);
      }
    }
    sub.textContent = parts.join(" · ");
    main.appendChild(sub);

    if (item.overview) {
      const ov = document.createElement("div");
      ov.className = "item-overview";
      ov.textContent = item.overview;
      main.appendChild(ov);
    }

    if (isBusyRot) {
      main.appendChild(createProgressBox(rot.progress, true));
      if (rot.status === "queued") {
        const st = main.querySelector('[data-role="progress-stats"]');
        if (st) st.textContent = rot.progress_text || "Queued (waiting for transfer slot)...";
      }
    } else {
      main.appendChild(createProgressBox(exp ? exp.progress : null, isBusyExport));
      if (isQueuedExport) {
        const st = main.querySelector('[data-role="progress-stats"]');
        if (st) st.textContent = exp.progress_text || "Queued (waiting for transfer slot)...";
      }
    }

    const errText = (rot && rot.last_error) || (exp && exp.status === "failed" && exp.last_error);
    if (errText) {
      const errBox = document.createElement("div");
      errBox.className = "item-error";
      errBox.textContent = errText;
      main.appendChild(errBox);
    }

    const actions = document.createElement("div");
    actions.className = "item-actions";
    actions.dataset.role = "local-actions";

    if (isBusyExport) {
      const statusBtn = makeButton(isQueuedExport ? "Queued..." : "Exporting...", "btn-secondary btn-sm", () => {});
      statusBtn.disabled = true;
      actions.appendChild(statusBtn);
      actions.appendChild(
        makeButton("Cancel", "btn-danger btn-sm", () => cancelJob("export", exp.id))
      );
    } else if (rot) {
      if (rot.status === "active") {
        const manageBtn = makeButton("Manage", "btn-secondary btn-sm", () => openExpiryModal(rot));
        manageBtn.title = "Manage expiration and lifecycle actions";
        actions.appendChild(manageBtn);
      } else if (rot.status === "queued" || rot.status === "importing") {
        actions.appendChild(
          makeButton("Cancel", "btn-danger btn-sm", () => cancelJob("rotation", rot.id))
        );
      } else if (rot.status === "failed" || rot.status === "cancelled") {
        actions.appendChild(
          makeButton("Retry", "btn-primary btn-sm", () => retryJob("rotation", rot.id))
        );
        actions.appendChild(
          makeButton("Dismiss", "btn-secondary btn-sm", () => dismissHistory(rot.id))
        );
      } else if (rot.status === "removed") {
        actions.appendChild(
          makeButton("Dismiss", "btn-secondary btn-sm", () => dismissHistory(rot.id))
        );
      }
    } else if (isRetryableExport) {
      actions.appendChild(
        makeButton("Retry", "btn-primary btn-sm", () => retryJob("export", exp.id))
      );
      actions.appendChild(
        makeButton("Export", "btn-secondary btn-sm", () => openExportModal(item))
      );
      const refreshMetaBtn = makeButton("Refresh Metadata", "btn-outline btn-sm", (e) => {
        e.preventDefault();
        e.stopPropagation();
        refreshItemMetadata(item, refreshMetaBtn);
      });
      refreshMetaBtn.type = "button";
      refreshMetaBtn.title = `Refresh TMDB metadata & poster for "${item.folder_name}"`;
      actions.appendChild(refreshMetaBtn);
    } else {
      actions.appendChild(
        makeButton("Export", "btn-primary btn-sm", () => openExportModal(item))
      );
      const refreshMetaBtn = makeButton("Refresh Metadata", "btn-outline btn-sm", (e) => {
        e.preventDefault();
        e.stopPropagation();
        refreshItemMetadata(item, refreshMetaBtn);
      });
      refreshMetaBtn.type = "button";
      refreshMetaBtn.title = `Refresh TMDB metadata & poster for "${item.folder_name}"`;
      actions.appendChild(refreshMetaBtn);
    }

    card.appendChild(createCardCheckbox(itemKeyForTab("local", item), card, item.display_title));
    card.appendChild(createPosterThumb(item.poster_url, item.media_type, item.display_title));
    card.appendChild(main);
    card.appendChild(actions);
    list.appendChild(card);
  }
  updateBulkBar();
  scheduleScrollNavUpdate();
}

let scrollNavRaf = 0;

function updateScrollNav() {
  scrollNavRaf = 0;
  const nav = $("#scroll-nav");
  const topBtn = $("#scroll-top-btn");
  const bottomBtn = $("#scroll-bottom-btn");
  if (!nav) return;

  const doc = document.documentElement;
  const scrollHeight = doc.scrollHeight;
  const innerHeight = window.innerHeight;
  const scrollable = scrollHeight > innerHeight + 80;
  nav.classList.toggle("is-hidden", !scrollable);
  if (!scrollable) return;

  const scrollY = window.scrollY || doc.scrollTop || 0;
  if (topBtn) topBtn.disabled = scrollY <= 40;
  if (bottomBtn) bottomBtn.disabled = scrollY + innerHeight >= scrollHeight - 40;
}

function scheduleScrollNavUpdate() {
  if (scrollNavRaf) return;
  scrollNavRaf = window.requestAnimationFrame(updateScrollNav);
}

function patchExportDom(job) {
  const p = job.progress || {};
  const pct = Math.min(100, Math.max(0, Number(p.percent || 0)));
  const progressLine = formatProgressLine(job.progress);

  let card = document.querySelector(`[data-export-id="${job.id}"]`);
  if (!card && job.local_path) {
    card = document.getElementById(localCardId(job.local_path));
    if (card) card.dataset.exportId = String(job.id);
  }
  if (!card) return;

  const badge = card.querySelector('[data-role="local-drive-badge"]');
  if (badge) {
    badge.className = job.status === "queued" ? "badge badge-queued" : "badge badge-importing";
    const pctText = job.progress ? `${Number(job.progress.percent || 0).toFixed(0)}%` : "";
    badge.textContent =
      job.status === "queued" ? "Queued" : pctText ? `Exporting · ${pctText}` : "Exporting";
  }

  const wrap = card.querySelector('[data-role="progress-wrap"]');
  if (wrap) wrap.classList.remove("hidden");

  const fill = card.querySelector('[data-role="progress-fill"]');
  if (fill) fill.style.width = `${pct}%`;

  const statsEl = card.querySelector('[data-role="progress-stats"]');
  if (statsEl) {
    statsEl.textContent =
      job.status === "queued"
        ? job.progress_text || "Queued (waiting for transfer slot)..."
        : job.progress_text && job.progress_text.startsWith("Verifying")
          ? job.progress_text
          : progressLine;
  }

  const btn = card.querySelector('[data-role="local-actions"] button');
  if (btn) {
    btn.disabled = true;
    btn.textContent = job.status === "queued" ? "Queued..." : "Exporting...";
    btn.className = "btn btn-secondary btn-sm";
  }
}

async function pollJobs() {
  if (state.pollInFlight) return;
  state.pollInFlight = true;
  try {
    const rotIdsParam = state.trackedJobIds.join(",");
    const expIdsParam = state.trackedExportIds.join(",");
    const data = await api(
      `/api/jobs?ids=${encodeURIComponent(rotIdsParam)}&export_ids=${encodeURIComponent(expIdsParam)}`
    );
    const jobs = data.items || [];
    const exportJobs = data.export_items || [];

    const trackedSet = new Set(state.trackedJobIds);
    const trackedExpSet = new Set(state.trackedExportIds);
    let needsRotationRefresh = false;
    let needsExportRefresh = false;

    for (const job of jobs) {
      const isBusy = job.status === "queued" || job.status === "importing" || job.status === "removing";
      const prevStatus = state.trackedJobStatuses[job.id];
      if (isBusy) {
        if (!trackedSet.has(job.id) || (prevStatus && prevStatus !== job.status)) {
          needsRotationRefresh = true;
        } else {
          patchJobDom(job);
        }
      } else if (trackedSet.has(job.id)) {
        needsRotationRefresh = true;
      }
    }

    const returnedIds = new Set(jobs.map((j) => j.id));
    for (const tid of state.trackedJobIds) {
      if (!returnedIds.has(tid)) needsRotationRefresh = true;
    }

    for (const exp of exportJobs) {
      const isBusy = exp.status === "queued" || exp.status === "exporting";
      const prevStatus = state.trackedExportStatuses[exp.id];
      if (isBusy) {
        if (!trackedExpSet.has(exp.id) || (prevStatus && prevStatus !== exp.status)) {
          needsExportRefresh = true;
        } else {
          patchExportDom(exp);
        }
      } else if (trackedExpSet.has(exp.id)) {
        needsExportRefresh = true;
      }
    }

    const returnedExpIds = new Set(exportJobs.map((j) => j.id));
    for (const eid of state.trackedExportIds) {
      if (!returnedExpIds.has(eid)) needsExportRefresh = true;
    }

    if (needsRotationRefresh || needsExportRefresh) {
      await Promise.all([
        loadRotations(),
        loadCatalog(false),
        loadLocalLibrary(false),
        loadHealth(),
      ]);
    }
  } catch (err) {
    // Keep polling quietly on transient network hiccups
  } finally {
    state.pollInFlight = false;
  }
}

function syncPolling() {
  const busyRots = state.rotationItems.filter((r) =>
    ["queued", "importing", "removing"].includes(r.status)
  );
  const busyExps = state.localItems.filter(
    (l) => l.export_job && ["queued", "exporting"].includes(l.export_job.status)
  );

  state.trackedJobIds = busyRots.map((r) => r.id);
  state.trackedJobStatuses = Object.fromEntries(busyRots.map((r) => [r.id, r.status]));
  state.trackedExportIds = busyExps.map((l) => l.export_job.id);
  state.trackedExportStatuses = Object.fromEntries(
    busyExps.map((l) => [l.export_job.id, l.export_job.status])
  );

  const busyCount = state.trackedJobIds.length + state.trackedExportIds.length;
  const activeBadge = $("#activity-active-badge");
  if (activeBadge) {
    activeBadge.textContent = String(busyCount);
    activeBadge.classList.toggle("hidden", busyCount === 0);
  }

  const hasBusy = busyCount > 0;
  if (hasBusy && !state.pollTimer) {
    state.pollTimer = setInterval(pollJobs, 1200);
  } else if (!hasBusy && state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

function itemKeyForTab(tabName, item) {
  if (tabName === "catalog") return item.remote_path;
  if (item.local_path) return item.local_path;
  return item.rotation ? `rot:${item.rotation.id}` : item.folder_name;
}

function getSelectedItemsForActiveTab() {
  const tab = state.activeTab;
  const visible = state.visibleItems[tab] || [];
  return visible.filter((item) => state.selectedKeys.has(itemKeyForTab(tab, item)));
}

function clearSelection() {
  state.selectedKeys.clear();
  document.querySelectorAll(".card-select-checkbox").forEach((cb) => {
    cb.checked = false;
  });
  document.querySelectorAll(".item-card.selected").forEach((card) => {
    card.classList.remove("selected");
  });
  updateBulkBar();
}

function selectAllVisible() {
  const tab = state.activeTab;
  const visible = state.visibleItems[tab] || [];
  for (const item of visible) {
    state.selectedKeys.add(itemKeyForTab(tab, item));
  }
  document.querySelectorAll(`#tab-${tab} .card-select-checkbox`).forEach((cb) => {
    cb.checked = true;
    const card = cb.closest(".item-card");
    if (card) card.classList.add("selected");
  });
  updateBulkBar();
}

function updateBulkBar() {
  const bar = $("#bulk-bar");
  const countEl = $("#bulk-count");
  const actionsEl = $("#bulk-actions");
  if (!bar || !countEl || !actionsEl) return;

  const selected = getSelectedItemsForActiveTab();
  if (!selected.length) {
    bar.classList.add("hidden");
    actionsEl.replaceChildren();
    return;
  }

  bar.classList.remove("hidden");
  countEl.textContent = `${selected.length} selected`;
  actionsEl.replaceChildren();

  if (state.activeTab === "catalog") {
    const remoteOnlyCount = selected.filter((it) => it.local_status === "remote_only").length;
    const btn = makeButton(
      remoteOnlyCount > 0 ? `Import Selected (${remoteOnlyCount})` : "Import Selected",
      "btn-primary btn-sm",
      () => runBulkImport(selected)
    );
    btn.disabled = remoteOnlyCount === 0;
    actionsEl.appendChild(btn);
  } else if (state.activeTab === "local") {
    const exportable = selected.filter(
      (it) =>
        !it._fromRotationOnly &&
        !it.rotation &&
        !(it.export_job && ["queued", "exporting"].includes(it.export_job.status))
    );
    const activeRots = selected
      .map((it) => it.rotation)
      .filter((r) => r && r.status === "active");

    if (exportable.length > 0) {
      actionsEl.appendChild(
        makeButton(`Export Selected (${exportable.length})`, "btn-primary btn-sm", () =>
          openBulkExportModal(exportable)
        )
      );
    }
    if (activeRots.length > 0) {
      actionsEl.appendChild(
        makeButton(`Extend +30d (${activeRots.length})`, "btn-secondary btn-sm", () =>
          runBulkExtend(activeRots, 30)
        )
      );
      actionsEl.appendChild(
        makeButton(`Unmanage Selected (${activeRots.length})`, "btn-outline btn-sm", () =>
          openBulkUnmanageModal(activeRots)
        )
      );
    }
    if (exportable.length === 0 && activeRots.length === 0) {
      const btn = makeButton("Export Selected", "btn-primary btn-sm", () => {});
      btn.disabled = true;
      actionsEl.appendChild(btn);
    }
  }
}

async function runBulkImport(selected) {
  const eligible = selected.filter((it) => it.local_status === "remote_only");
  if (!eligible.length) {
    toast("Select at least one Remote Only title to import", "error");
    return;
  }
  let queued = 0;
  const errors = [];
  for (const item of eligible) {
    try {
      await api("/api/rotations/import", {
        method: "POST",
        body: JSON.stringify({
          remote_path: item.remote_path,
          media_type: item.media_type,
          title: item.display_title,
          ttl_days: 30,
          pinned: false,
        }),
      });
      queued += 1;
    } catch (err) {
      errors.push(`${item.display_title}: ${err.message}`);
    }
  }
  clearSelection();
  if (queued > 0) {
    toast(`Queued ${queued} import${queued === 1 ? "" : "s"} (30d TTL)`);
  }
  if (errors.length) {
    toast(errors[0], "error");
  }
  await Promise.all([loadRotations(), loadCatalog(false), loadLocalLibrary(false), loadHealth()]);
}

async function runBulkExtend(selected, days) {
  const eligible = selected.filter((it) => it.status === "active");
  if (!eligible.length) {
    toast("Select at least one active rotation item", "error");
    return;
  }
  let okCount = 0;
  const errors = [];
  for (const item of eligible) {
    try {
      await api(`/api/rotations/${item.id}/extend`, {
        method: "POST",
        body: JSON.stringify({ days }),
      });
      okCount += 1;
    } catch (err) {
      errors.push(`${item.title}: ${err.message}`);
    }
  }
  clearSelection();
  if (okCount > 0) {
    toast(`Extended ${okCount} title${okCount === 1 ? "" : "s"} by +${days} days`);
  }
  if (errors.length) {
    toast(errors[0], "error");
  }
  await Promise.all([loadRotations(), loadCatalog(false), loadLocalLibrary(false)]);
}

function switchTab(tabName) {
  state.activeTab = tabName;
  clearSelection();
  document.querySelectorAll(".tab").forEach((el) => {
    const active = el.dataset.tab === tabName;
    el.classList.toggle("active", active);
    el.setAttribute("aria-selected", active ? "true" : "false");
  });
  document.querySelectorAll(".tab-panel").forEach((el) => {
    el.classList.toggle("active", el.id === `tab-${tabName}`);
  });
  scheduleScrollNavUpdate();
}

function openActivityDrawer() {
  const backdrop = $("#activity-drawer-backdrop");
  const trigger = $("#activity-drawer-btn");
  if (!backdrop) return;
  backdrop.classList.remove("hidden");
  if (trigger) trigger.setAttribute("aria-expanded", "true");
  loadActivity();
}

function closeActivityDrawer() {
  const backdrop = $("#activity-drawer-backdrop");
  const trigger = $("#activity-drawer-btn");
  if (!backdrop) return;
  backdrop.classList.add("hidden");
  if (trigger) trigger.setAttribute("aria-expanded", "false");
}

function openTtlModal(target) {
  state.ttlTarget = target;
  state.ttlMode = "30";
  const isAdopt = target.mode === "adopt";
  $("#ttl-modal-title").textContent = isAdopt ? "Add Existing Local Folder to Rotation" : "Import Title from Drive";
  $("#ttl-confirm-btn").textContent = isAdopt ? "Add to Rotation" : "Start Import";
  $("#ttl-subject").textContent = target.item.display_title;
  const sizeHint = target.item.size_bytes > 0 ? ` (${formatBytes(target.item.size_bytes)})` : "";
  $("#ttl-subpath").textContent = isAdopt
    ? `Local: ${target.localFolderName} ↔ Drive: ${target.item.remote_path}${sizeHint}`
    : `${target.item.remote_path}${sizeHint}`;

  const defaultDate = new Date(Date.now() + 30 * 86400 * 1000).toISOString().slice(0, 10);
  $("#custom-date-input").value = defaultDate;
  $("#custom-date-input").min = new Date().toISOString().slice(0, 10);

  document.querySelectorAll(".preset-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === "30");
  });
  $("#custom-date-row").classList.add("hidden");
  $("#ttl-modal").classList.remove("hidden");
}

function closeTtlModal() {
  $("#ttl-modal").classList.add("hidden");
  state.ttlTarget = null;
}

async function confirmTtlModal() {
  if (!state.ttlTarget) return;
  const { mode, item, localFolderName } = state.ttlTarget;
  const payload = {
    remote_path: item.remote_path,
    media_type: item.media_type,
    title: item.display_title,
    pinned: state.ttlMode === "pinned",
  };
  if (state.ttlMode === "custom") {
    const val = $("#custom-date-input").value;
    if (!val) {
      toast("Select a custom expiration date", "error");
      return;
    }
    payload.expires_at = val;
  } else if (state.ttlMode !== "pinned") {
    payload.ttl_days = Number(state.ttlMode);
  }

  const btn = $("#ttl-confirm-btn");
  btn.disabled = true;
  try {
    if (mode === "adopt") {
      payload.local_folder_name = localFolderName;
      await api("/api/rotations/adopt", { method: "POST", body: JSON.stringify(payload) });
      toast(`Added "${item.display_title}" to rotation`);
      closeTtlModal();
      await Promise.all([loadRotations(), loadCatalog(false), loadHealth()]);
    } else {
      const res = await api("/api/rotations/import", { method: "POST", body: JSON.stringify(payload) });
      const created = res.item;
      toast(`Started importing "${item.display_title}"`);
      closeTtlModal();

      // Update just this Drive Catalog card in place without re-rendering all catalog rows
      if (created) {
        item.local_status = "managed";
        item.rotation = created;
        const catCard = document.getElementById(catalogCardId(item.remote_path));
        if (catCard) {
          catCard.dataset.catalogRotationId = String(created.id);
          const catActions = catCard.querySelector('[data-role="catalog-actions"]');
          if (catActions) {
            catActions.replaceChildren(
              makeButton("Manage", "btn-secondary btn-sm", () => switchTab("local")),
              makeButton("Cancel", "btn-danger btn-sm", () => cancelJob("rotation", created.id))
            );
          }
          patchJobDom(created);
        }
      }
      await Promise.all([loadRotations(), loadHealth()]);
    }
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
  }
}

async function cancelJob(kind, id) {
  try {
    await api(`/api/jobs/${id}/cancel?kind=${encodeURIComponent(kind)}`, { method: "POST" });
    toast(kind === "rotation" ? "Import cancelled & partial files removed" : "Export cancelled");
    await Promise.all([loadRotations(), loadCatalog(false), loadLocalLibrary(false), loadHealth()]);
  } catch (err) {
    toast(err.message, "error");
    await Promise.all([loadRotations(), loadLocalLibrary(false)]);
  }
}

async function retryJob(kind, id) {
  try {
    await api(`/api/jobs/${id}/retry?kind=${encodeURIComponent(kind)}`, { method: "POST" });
    toast(kind === "rotation" ? "Import re-queued" : "Export re-queued");
    await Promise.all([loadRotations(), loadCatalog(false), loadLocalLibrary(false), loadHealth()]);
  } catch (err) {
    toast(err.message, "error");
  }
}

function normalizeCatalogGroupTitle(raw) {
  let text = String(raw || "")
    .replace(/\[[^\]]*\]/g, " ")
    .replace(/_/g, " ")
    .replace(/(?<!\d)\.(?!\d)/g, " ");
  text = text
    .replace(
      /(?<![a-z0-9])(?:1080p|720p|2160p|4k|uhd|bluray|blu-ray|bdrip|brrip|webrip|web-dl|webdl|web|hdtv|remux|x264|x265|h\.?264|h\.?265|hevc|10bit|8bit|aac|ac3|eac3|atmos|yts|yify)(?![a-z0-9])/gi,
      " "
    )
    .replace(/\bS\d{1,2}(?:-S?\d{1,2})?\b|\bSeason\s*\d+(?:-\d+)?\b/gi, " ")
    .replace(/\b(19\d{2}|20\d{2})\b/g, " ");
  return text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, " ")
    .trim();
}

function resolveCatalogGroupYear(item) {
  const py = Number(item.production_year);
  if (Number.isInteger(py) && py >= 1900 && py <= 2099) return py;
  const m = String(item.folder_name || "").match(/\b(19\d{2}|20\d{2})\b/);
  return m ? Number(m[1]) : null;
}

function recomputeCatalogDuplicates() {
  const titleYears = new Map();
  const parsed = state.catalogItems.map((it) => {
    const mt = it.media_type || "movie";
    const nt = normalizeCatalogGroupTitle(it.metadata_title || it.display_title || it.folder_name);
    const yr = resolveCatalogGroupYear(it);
    if (nt && yr !== null) {
      const tk = `${mt}|${nt}`;
      if (!titleYears.has(tk)) titleYears.set(tk, new Set());
      titleYears.get(tk).add(yr);
    }
    return { it, mt, nt, yr };
  });

  const groups = new Map();
  const keyFor = (rec) => {
    if (!rec.nt) return `${rec.mt}|__folder__:${rec.it.folder_name}|${rec.yr ?? ""}`;
    let effYear = rec.yr;
    const years = titleYears.get(`${rec.mt}|${rec.nt}`);
    if (effYear === null && years && years.size === 1) {
      effYear = years.values().next().value;
    }
    return `${rec.mt}|${rec.nt}|${effYear ?? ""}`;
  };

  for (const rec of parsed) {
    const gk = keyFor(rec);
    if (!groups.has(gk)) groups.set(gk, []);
    groups.get(gk).push(rec.it);
  }

  for (const rec of parsed) {
    const members = groups.get(keyFor(rec)) || [rec.it];
    rec.it.duplicate_count = members.length;
    rec.it.duplicate_siblings = members
      .filter((m) => m.folder_name !== rec.it.folder_name)
      .map((m) => ({
        folder_name: m.folder_name,
        size_bytes: m.size_bytes,
        file_count: m.file_count,
        quality_tag: m.quality_tag,
      }));
  }
}

function syncLocalMatchesForCatalogChange(mediaType, oldFolderName, newFolderName = null, newQualityTag = null) {
  state.localItems = state.localItems.map((loc) => {
    if (loc.media_type !== mediaType || !Array.isArray(loc.drive_matches)) return loc;
    let changed = false;
    const nextMatches = [];
    for (const m of loc.drive_matches) {
      if (m.folder_name === oldFolderName) {
        changed = true;
        if (newFolderName !== null) {
          nextMatches.push({
            ...m,
            folder_name: newFolderName,
            quality_tag: newQualityTag ?? m.quality_tag,
            match_type: loc.folder_name === newFolderName ? "exact" : "similar",
          });
        }
      } else {
        nextMatches.push(m);
      }
    }
    if (!changed) return loc;
    const hasExact = nextMatches.some((m) => m.match_type === "exact");
    return {
      ...loc,
      drive_matches: nextMatches,
      matched_drive_folders: nextMatches.map((m) => m.folder_name),
      drive_status: hasExact ? "on_drive_exact" : nextMatches.length > 0 ? "on_drive_similar" : "local_only",
    };
  });
}

function renderCatalogPreservingScroll() {
  const savedScrollY = Number(window.scrollY || 0);
  recomputeCatalogDuplicates();
  renderCatalog();
  if (state.localItems.length) {
    renderLocalLibrary();
  }
  if (typeof window.scrollTo === "function") {
    window.scrollTo(0, savedScrollY);
    window.requestAnimationFrame(() => window.scrollTo(0, savedScrollY));
  }
}

async function renameCatalogFolder(item, btn = null) {
  const input = window.prompt("Rename folder on Google Drive:", item.folder_name);
  if (input === null) return;
  const newName = input.trim();
  if (!newName || newName === item.folder_name) return;
  if (newName.includes("/") || newName.includes("\\") || newName === "." || newName === "..") {
    toast("Folder name cannot contain / or ..", "error");
    return;
  }

  const origText = btn ? btn.textContent : "Rename";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Renaming...";
  }

  try {
    const res = await api("/api/catalog/rename", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        media_type: item.media_type,
        old_folder_name: item.folder_name,
        new_folder_name: newName,
      }),
    });

    state.selectedKeys.delete(item.remote_path);
    const updatedItem = res && res.item ? res.item : null;
    const newRemotePath =
      (res && res.new_remote_path) ||
      (updatedItem && updatedItem.remote_path) ||
      item.remote_path.replace(/[^/]+$/, newName);

    state.catalogItems = state.catalogItems.map((it) => {
      if (it.media_type === item.media_type && it.folder_name === item.folder_name) {
        if (updatedItem) {
          return { ...it, ...updatedItem };
        }
        return {
          ...it,
          folder_name: newName,
          remote_path: newRemotePath,
        };
      }
      return it;
    });

    syncLocalMatchesForCatalogChange(
      item.media_type,
      item.folder_name,
      newName,
      updatedItem ? updatedItem.quality_tag : item.quality_tag
    );
    renderCatalogPreservingScroll();
    toast(`Renamed Drive folder to "${newName}"`);
    loadRotations();
    loadActivity();
  } catch (err) {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origText;
    }
    toast(err.message || "Failed to rename Drive folder", "error");
  }
}

async function deleteCatalogFolder(item, btn = null) {
  const sizeText = item.size_bytes > 0 ? formatBytes(item.size_bytes) : "0 B";
  const fileCount = Number(item.file_count || 0);
  const confirmed = window.confirm(
    `Permanently delete '${item.folder_name}' (${sizeText}, ${fileCount} files) from Google Drive? This cannot be undone.`
  );
  if (!confirmed) return;

  const origText = btn ? btn.textContent : "Delete";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Deleting...";
  }

  try {
    await api("/api/catalog/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        media_type: item.media_type,
        folder_name: item.folder_name,
      }),
    });

    state.selectedKeys.delete(item.remote_path);
    state.catalogItems = state.catalogItems.filter(
      (it) => !(it.media_type === item.media_type && it.folder_name === item.folder_name)
    );
    syncLocalMatchesForCatalogChange(item.media_type, item.folder_name, null);
    renderCatalogPreservingScroll();

    toast(`Deleted '${item.folder_name}' from Google Drive`);
    loadActivity();
  } catch (err) {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origText;
    }
    toast(err.message || "Failed to delete Drive folder", "error");
  }
}

function applyRefreshedMetadataToList(items, refreshed) {
  return items.map((entry) => {
    if (entry.media_type !== refreshed.media_type || entry.folder_name !== refreshed.folder_name) {
      return entry;
    }
    const next = {
      ...entry,
      cache_key: refreshed.cache_key,
      metadata_title: refreshed.metadata_title || entry.metadata_title,
      display_title: refreshed.display_title || refreshed.metadata_title || entry.display_title,
      production_year: refreshed.production_year ?? null,
      overview: refreshed.overview ?? null,
      jellyfin_item_id: refreshed.jellyfin_item_id ?? null,
      poster_url: refreshed.poster_url ?? null,
    };
    if (next.rotation) {
      next.rotation = {
        ...next.rotation,
        metadata_title: refreshed.metadata_title || next.rotation.metadata_title,
        production_year: refreshed.production_year ?? null,
        overview: refreshed.overview ?? null,
        poster_url: refreshed.poster_url ?? null,
      };
    }
    return next;
  });
}

async function refreshItemMetadata(item, btn = null) {
  const origText = btn ? btn.textContent : "Refresh Metadata";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Refreshing...";
  }
  try {
    const res = await api("/api/metadata/refresh", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        media_type: item.media_type,
        folder_name: item.folder_name,
      }),
    });
    const refreshed = res && res.item;
    if (!refreshed) {
      throw new Error("Empty metadata refresh response");
    }

    const savedScrollY = Number(window.scrollY || 0);
    state.catalogItems = applyRefreshedMetadataToList(state.catalogItems, refreshed);
    state.localItems = applyRefreshedMetadataToList(state.localItems, refreshed);
    state.rotationItems = applyRefreshedMetadataToList(state.rotationItems, refreshed);

    recomputeCatalogDuplicates();
    renderCatalog();
    renderLocalLibrary();
    updateLocalSummaryBar();

    if (typeof window.scrollTo === "function") {
      window.scrollTo(0, savedScrollY);
      window.requestAnimationFrame(() => window.scrollTo(0, savedScrollY));
    }

    toast(`Refreshed metadata for "${refreshed.metadata_title || item.folder_name}"`);
    loadActivity();
    return refreshed;
  } catch (err) {
    toast(err.message || "Failed to refresh metadata", "error");
    return null;
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origText;
    }
  }
}

async function extendRotation(id, days) {
  try {
    await api(`/api/rotations/${id}/extend`, {
      method: "POST",
      body: JSON.stringify({ days }),
    });
    toast(`Extended expiration by +${days} days`);
    await Promise.all([loadRotations(), loadCatalog(false)]);
  } catch (err) {
    toast(err.message, "error");
  }
}

async function togglePin(id, pinned) {
  try {
    await api(`/api/rotations/${id}/pin`, {
      method: "POST",
      body: JSON.stringify({ pinned }),
    });
    toast(pinned ? "Expiry paused (excluded from auto-deletion)" : "Expiry resumed");
    await Promise.all([loadRotations(), loadCatalog(false)]);
  } catch (err) {
    toast(err.message, "error");
  }
}

function toDatetimeLocalValue(isoOrMs) {
  const dt = typeof isoOrMs === "number" ? new Date(isoOrMs) : new Date(isoOrMs);
  if (Number.isNaN(dt.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
}

function openExpiryModal(item) {
  state.expiryTarget = item;
  state.expiryMode = "datetime";

  $("#expiry-subject").textContent = item.metadata_title || item.title;
  $("#expiry-current").textContent = item.pinned
    ? "Expiry is currently paused (no auto-expiry). Saving a date will resume auto-expiry."
    : item.expires_at
      ? `Current expiry: ${formatDate(item.expires_at)} (${formatCountdown(item)})`
      : "No expiration set";

  const baseMs = item.expires_at && !Number.isNaN(new Date(item.expires_at).getTime())
    ? new Date(item.expires_at).getTime()
    : Date.now() + 30 * 86400 * 1000;

  $("#expiry-datetime-input").value = toDatetimeLocalValue(baseMs);
  $("#expiry-datetime-input").min = toDatetimeLocalValue(Date.now() + 60 * 1000);
  const daysVal = Math.max(0.1, (baseMs - Date.now()) / 86400000);
  $("#expiry-days-input").value = Number(daysVal.toFixed(1));

  const pauseBtn = $("#manage-pause-btn");
  if (pauseBtn) {
    pauseBtn.textContent = item.pinned ? "Resume Expiry" : "Pause Expiry";
  }

  document.querySelectorAll("#expiry-presets .preset-btn").forEach((b) => b.classList.remove("active"));
  $("#expiry-modal").classList.remove("hidden");
}

function closeExpiryModal() {
  $("#expiry-modal").classList.add("hidden");
  state.expiryTarget = null;
}

async function quickExtendExpiryModal(days) {
  if (!state.expiryTarget) return;
  const id = state.expiryTarget.id;
  const btn30 = $("#expiry-extend-30-btn");
  const btn90 = $("#expiry-extend-90-btn");
  if (btn30) btn30.disabled = true;
  if (btn90) btn90.disabled = true;
  try {
    closeExpiryModal();
    await extendRotation(id, days);
  } finally {
    if (btn30) btn30.disabled = false;
    if (btn90) btn90.disabled = false;
  }
}

async function saveExpiryModal() {
  if (!state.expiryTarget) return;
  const id = state.expiryTarget.id;
  const payload = {};

  if (state.expiryMode === "days") {
    const days = Number($("#expiry-days-input").value);
    if (!Number.isFinite(days) || days <= 0 || days > 3650) {
      toast("Enter a valid number of days (> 0 and <= 3650)", "error");
      return;
    }
    payload.days_left = days;
  } else {
    const dtVal = $("#expiry-datetime-input").value;
    if (!dtVal) {
      toast("Select an expiration date and time", "error");
      return;
    }
    const parsed = new Date(dtVal);
    if (Number.isNaN(parsed.getTime()) || parsed.getTime() <= Date.now()) {
      toast("Expiration date/time must be in the future", "error");
      return;
    }
    payload.expires_at = parsed.toISOString();
  }

  const btn = $("#expiry-save-btn");
  btn.disabled = true;
  try {
    const res = await api(`/api/rotations/${id}/expiry`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    const updated = res.item;
    closeExpiryModal();
    toast(`Updated expiration (${formatCountdown(updated)})`);
    await Promise.all([loadRotations(), loadCatalog(false), loadHealth()]);
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
  }
}

function openBulkUnmanageModal(selected) {
  const eligible = selected.filter((it) => it.status === "active");
  if (!eligible.length) {
    toast("Select at least one active rotation item", "error");
    return;
  }
  state.removeTargetId = eligible.map((it) => it.id);
  state.removeMode = "bulk_unmanage";
  const confirmBtn = $("#remove-confirm-btn");
  $("#remove-modal-title").textContent = "Unmanage Selected Titles";
  $("#remove-modal-text").textContent = `Stop rotating ${eligible.length} selected title${eligible.length === 1 ? "" : "s"} and keep all local files on disk?`;
  $("#remove-modal-note").textContent =
    "No local files or Drive copies will be deleted. Selected titles stop auto-expiring and are removed from Jellyfin's Leaving Soon collection.";
  confirmBtn.textContent = `Unmanage (${eligible.length})`;
  confirmBtn.className = "btn btn-primary";
  $("#remove-modal").classList.remove("hidden");
}

function openRemoveModal(item, mode = "remove") {
  state.removeTargetId = item.id;
  state.removeMode = mode;
  const label = item.metadata_title || item.title;
  const confirmBtn = $("#remove-confirm-btn");

  if (mode === "unmanage") {
    $("#remove-modal-title").textContent = "Stop Rotating & Unmanage";
    $("#remove-modal-text").textContent = `Stop rotating "${label}" and keep local files on disk? (${item.local_path})`;
    $("#remove-modal-note").textContent =
      "Local files and the Drive remote copy remain completely untouched. The item stops auto-expiring and is removed from Jellyfin's Leaving Soon collection.";
    confirmBtn.textContent = "Unmanage";
    confirmBtn.className = "btn btn-primary";
  } else {
    const remoteLabel = state.rcloneRemote || "your remote storage";
    $("#remove-modal-title").textContent = "Remove Local Copy";
    $("#remove-modal-text").textContent = `Delete "${label}" (${item.local_path}) from local disk now? (Remote copy on ${remoteLabel} remains intact)`;
    $("#remove-modal-note").innerHTML =
      "Safety check: <code>rclone lsjson</code> will verify matching files exist on the remote before deleting the local folder. Jellyfin will be refreshed immediately afterward.";
    confirmBtn.textContent = "Remove Now";
    confirmBtn.className = "btn btn-danger";
  }
  $("#remove-modal").classList.remove("hidden");
}

function closeRemoveModal() {
  state.removeTargetId = null;
  state.removeMode = "remove";
  $("#remove-modal").classList.add("hidden");
}

async function confirmRemove() {
  if (!state.removeTargetId) return;
  const idOrIds = state.removeTargetId;
  const mode = state.removeMode;
  const btn = $("#remove-confirm-btn");
  btn.disabled = true;
  try {
    if (mode === "bulk_unmanage" && Array.isArray(idOrIds)) {
      let okCount = 0;
      const errors = [];
      for (const id of idOrIds) {
        try {
          await api(`/api/rotations/${id}/unmanage`, { method: "POST" });
          okCount += 1;
        } catch (err) {
          errors.push(err.message);
        }
      }
      closeRemoveModal();
      clearSelection();
      if (okCount > 0) {
        toast(`Stopped rotating ${okCount} title${okCount === 1 ? "" : "s"}; local files kept`);
      }
      if (errors.length) {
        toast(errors[0], "error");
      }
    } else if (mode === "unmanage") {
      await api(`/api/rotations/${idOrIds}/unmanage`, { method: "POST" });
      closeRemoveModal();
      toast("Stopped rotating; local files kept on disk");
    } else {
      await api(`/api/rotations/${idOrIds}`, { method: "DELETE" });
      closeRemoveModal();
      toast("Local folder verified on Drive, removed, and Jellyfin refreshed");
    }
    await Promise.all([loadRotations(), loadCatalog(false), loadLocalLibrary(false), loadHealth()]);
  } catch (err) {
    toast(err.message, "error");
    await loadRotations();
  } finally {
    btn.disabled = false;
  }
}

async function dismissHistory(id) {
  try {
    await api(`/api/rotations/${id}/history`, { method: "DELETE" });
    await loadRotations();
  } catch (err) {
    toast(err.message, "error");
  }
}

function openBulkExportModal(selected) {
  const eligible = selected.filter(
    (it) => !(it.export_job && ["queued", "exporting"].includes(it.export_job.status))
  );
  if (!eligible.length) {
    toast("All selected items are already queued or exporting", "error");
    return;
  }
  state.exportTarget = { bulk: true, items: eligible };
  state.exportPostAction = "keep_local";
  state.exportTtlMode = "30";

  const totalBytes = eligible.reduce((sum, it) => sum + Number(it.size_bytes || 0), 0);
  $("#export-subject").textContent = `Export ${eligible.length} Selected Item${eligible.length === 1 ? "" : "s"}`;
  $("#export-subpath").textContent = `Total size: ${formatBytes(totalBytes)} (${eligible.map((it) => it.folder_name).slice(0, 3).join(", ")}${eligible.length > 3 ? ` +${eligible.length - 3} more` : ""})`;

  const warn = $("#export-drive-warning");
  const onDriveCount = eligible.filter((it) => it.drive_status && it.drive_status !== "local_only").length;
  if (onDriveCount > 0) {
    warn.textContent = `${onDriveCount} selected folder${onDriveCount === 1 ? "" : "s"} already match existing Drive folders; rclone copy will upload only missing or changed files.`;
    warn.classList.remove("hidden");
  } else {
    warn.classList.add("hidden");
  }
  const matchesBox = $("#export-matches-box");
  if (matchesBox) matchesBox.classList.add("hidden");
  state.exportReplaceMode = "separate";
  updateExportModalModeUI();

  document.querySelectorAll("#export-post-options .preset-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.action === "keep_local");
  });
  document.querySelectorAll("#export-ttl-presets .preset-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === "30");
  });
  const defaultDate = new Date(Date.now() + 30 * 86400 * 1000).toISOString().slice(0, 10);
  $("#export-custom-date-input").value = defaultDate;
  $("#export-custom-date-input").min = new Date().toISOString().slice(0, 10);
  $("#export-ttl-section").classList.add("hidden");
  $("#export-custom-date-row").classList.add("hidden");
  $("#export-modal").classList.remove("hidden");
}

function extractExplicitResolution(qualityTag, folderName) {
  const hay = `${qualityTag || ""} ${folderName || ""}`;
  if (/(?<![a-z0-9])(2160p|4k)(?![a-z0-9])/i.test(hay)) return "2160p";
  if (/(?<![a-z0-9])1080p(?![a-z0-9])/i.test(hay)) return "1080p";
  if (/(?<![a-z0-9])720p(?![a-z0-9])/i.test(hay)) return "720p";
  if (/(?<![a-z0-9])480p(?![a-z0-9])/i.test(hay)) return "480p";
  return null;
}

function shouldDefaultSeparateExport(localItem, matchedDriveItem) {
  if (!localItem || !matchedDriveItem) return false;
  const localRes = extractExplicitResolution(localItem.quality_tag, localItem.folder_name);
  const matchRes = extractExplicitResolution(matchedDriveItem.quality_tag, matchedDriveItem.folder_name);
  return Boolean(localRes && matchRes && localRes !== matchRes);
}

function getSelectedExportMatchFolder(item) {
  const matches = Array.isArray(item?.drive_matches) ? item.drive_matches : [];
  if (!matches.length) return "";
  const replaceSelect = $("#export-replace-select");
  return (replaceSelect && replaceSelect.value) || matches[0].folder_name || "";
}

function resolveMatchedRemotePath(item, folderName) {
  const base = String(item?.target_remote_path || "");
  if (!base || !folderName) return base;
  const idx = base.lastIndexOf("/");
  return idx >= 0 ? `${base.slice(0, idx + 1)}${folderName}` : base;
}

function updateExportModalModeUI() {
  const item = state.exportTarget;
  const isSingle = Boolean(item && !item.bulk);
  const matches = isSingle && Array.isArray(item.drive_matches) ? item.drive_matches : [];
  const mode = matches.length > 0 ? state.exportReplaceMode : "separate";
  const isLink = mode === "link";

  const replaceSelect = $("#export-replace-select");
  if (replaceSelect) {
    replaceSelect.disabled = mode === "separate";
  }

  if (isSingle) {
    if (isLink) {
      const targetFolder = getSelectedExportMatchFolder(item) || item.folder_name;
      const targetRemote = resolveMatchedRemotePath(item, targetFolder);
      $("#export-subpath").textContent = `${item.local_path} (${formatBytes(item.size_bytes)}) ↔ ${targetRemote} (skip upload)`;
    } else {
      $("#export-subpath").textContent = `${item.local_path} (${formatBytes(item.size_bytes)}) → ${item.target_remote_path}`;
    }
  }

  const postLabel = $("#export-post-action-label");
  if (postLabel) {
    postLabel.textContent = isLink ? "After linking existing Drive copy:" : "After verified upload:";
  }
  const keepLocalDesc = $("#export-desc-keep-local");
  if (keepLocalDesc) {
    keepLocalDesc.textContent = isLink
      ? "Link existing Drive backup and keep local files untouched"
      : "Back up to Drive and keep local files untouched";
  }
  const keepRotDesc = $("#export-desc-keep-rotation");
  if (keepRotDesc) {
    keepRotDesc.textContent = isLink
      ? "Link existing Drive copy and auto-expire local copy after TTL"
      : "Back up to Drive and auto-expire local copy after TTL";
  }
  const delDesc = $("#export-desc-delete-local");
  if (delDesc) {
    delDesc.textContent = isLink
      ? "Verify existing Drive copy via lsjson, then remove local copy"
      : "Verify every file size on Drive via lsjson, then remove local copy";
  }

  const confirmBtn = $("#export-confirm-btn");
  if (confirmBtn) {
    confirmBtn.textContent = isLink ? "Link Existing" : "Start Export";
  }
}

function openExportModal(item) {
  state.exportTarget = item;
  state.exportPostAction = "keep_local";
  state.exportTtlMode = "30";

  $("#export-subject").textContent = item.display_title;
  $("#export-subpath").textContent = `${item.local_path} (${formatBytes(item.size_bytes)}) → ${item.target_remote_path}`;

  const matches = Array.isArray(item.drive_matches) ? item.drive_matches : [];
  const matchesBox = $("#export-matches-box");
  const matchesList = $("#export-matches-list");
  const replaceSelect = $("#export-replace-select");
  const sepRadio = $("#export-mode-separate");
  const repRadio = $("#export-mode-replace");
  const linkRadio = $("#export-mode-link");

  if (matches.length > 0 && matchesBox && matchesList && replaceSelect && sepRadio && repRadio) {
    matchesList.innerHTML = "";
    replaceSelect.innerHTML = "";
    for (const m of matches) {
      const li = document.createElement("li");
      const bits = [formatBytes(m.size_bytes || 0), `${m.file_count || 0} files`];
      if (m.quality_tag) bits.push(m.quality_tag);
      li.textContent = `${m.folder_name} (${bits.join(" · ")})`;
      matchesList.appendChild(li);

      const opt = document.createElement("option");
      opt.value = m.folder_name;
      opt.textContent = m.quality_tag ? `${m.folder_name} (${m.quality_tag})` : m.folder_name;
      replaceSelect.appendChild(opt);
    }

    $("#export-mode-separate-label").textContent = `Upload as separate folder (${item.folder_name})`;
    const defaultSeparate = shouldDefaultSeparateExport(item, matches[0]);
    state.exportReplaceMode = defaultSeparate ? "separate" : "replace";
    sepRadio.checked = state.exportReplaceMode === "separate";
    repRadio.checked = state.exportReplaceMode === "replace";
    if (linkRadio) linkRadio.checked = state.exportReplaceMode === "link";
    replaceSelect.classList.toggle("hidden", matches.length <= 1);
    matchesBox.classList.remove("hidden");
  } else if (matchesBox) {
    state.exportReplaceMode = "separate";
    matchesBox.classList.add("hidden");
  }
  updateExportModalModeUI();

  const warn = $("#export-drive-warning");
  const notes = [];
  if (!matches.length) {
    if (item.drive_status === "on_drive_exact") {
      notes.push(`Already exists on Drive (${item.matched_drive_folders[0]}). rclone copy will upload only missing or changed files.`);
    } else if (item.drive_status === "on_drive_similar") {
      notes.push(`Similar Drive folder found: ${item.matched_drive_folders.join(", ")}. Exporting will upload to ${item.target_remote_path}.`);
    }
  }
  if (item.has_partial) {
    notes.push("Incomplete *.partial files will be excluded automatically.");
  }
  if (notes.length) {
    warn.textContent = notes.join(" ");
    warn.classList.remove("hidden");
  } else {
    warn.classList.add("hidden");
  }

  document.querySelectorAll("#export-post-options .preset-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.action === "keep_local");
  });
  document.querySelectorAll("#export-ttl-presets .preset-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === "30");
  });
  const defaultDate = new Date(Date.now() + 30 * 86400 * 1000).toISOString().slice(0, 10);
  $("#export-custom-date-input").value = defaultDate;
  $("#export-custom-date-input").min = new Date().toISOString().slice(0, 10);
  $("#export-ttl-section").classList.add("hidden");
  $("#export-custom-date-row").classList.add("hidden");
  $("#export-modal").classList.remove("hidden");
}

function closeExportModal() {
  $("#export-modal").classList.add("hidden");
  state.exportTarget = null;
}

async function confirmExportModal() {
  if (!state.exportTarget) return;
  const basePayload = {
    post_action: state.exportPostAction,
    pinned: state.exportPostAction === "keep_rotation" && state.exportTtlMode === "pinned",
  };
  if (state.exportPostAction === "keep_rotation") {
    if (state.exportTtlMode === "custom") {
      const val = $("#export-custom-date-input").value;
      if (!val) {
        toast("Select a custom expiration date", "error");
        return;
      }
      basePayload.expires_at = val;
    } else if (state.exportTtlMode !== "pinned") {
      basePayload.ttl_days = Number(state.exportTtlMode);
    }
  }

  const btn = $("#export-confirm-btn");
  btn.disabled = true;
  try {
    if (state.exportTarget.bulk) {
      const items = state.exportTarget.items || [];
      let queued = 0;
      const errors = [];
      for (const item of items) {
        try {
          const res = await api("/api/exports", {
            method: "POST",
            body: JSON.stringify({
              ...basePayload,
              local_folder_name: item.folder_name,
              media_type: item.media_type,
            }),
          });
          queued += 1;
          if (res.item) item.export_job = res.item;
        } catch (err) {
          errors.push(`${item.display_title}: ${err.message}`);
        }
      }
      closeExportModal();
      clearSelection();
      if (queued > 0) {
        toast(`Queued ${queued} export${queued === 1 ? "" : "s"} to Drive`);
      }
      if (errors.length) {
        toast(errors[0], "error");
      }
      await Promise.all([loadLocalLibrary(false), loadRotations(), loadHealth()]);
    } else {
      const item = state.exportTarget;
      const singlePayload = {
        ...basePayload,
        local_folder_name: item.folder_name,
        media_type: item.media_type,
      };
      const matches = Array.isArray(item.drive_matches) ? item.drive_matches : [];
      if (matches.length > 0) {
        singlePayload.conflict_mode = state.exportReplaceMode;
        const selectedMatch = getSelectedExportMatchFolder(item);
        if (state.exportReplaceMode === "replace") {
          singlePayload.replace_remote_folder = selectedMatch;
          singlePayload.target_drive_folder = selectedMatch;
        } else if (state.exportReplaceMode === "link") {
          singlePayload.target_drive_folder = selectedMatch;
        }
      }
      const res = await api("/api/exports", {
        method: "POST",
        body: JSON.stringify(singlePayload),
      });
      const created = res.item;
      const isLinked = singlePayload.conflict_mode === "link" || (created && created.status === "completed");
      toast(
        isLinked
          ? `Linked "${item.display_title}" to existing Drive copy`
          : `Started exporting "${item.display_title}" to Drive`
      );
      closeExportModal();

      if (isLinked) {
        await Promise.all([loadLocalLibrary(false), loadRotations(), loadHealth()]);
      } else {
        if (created) {
          item.export_job = created;
          const card = document.getElementById(localCardId(item.local_path));
          if (card) {
            card.dataset.exportId = String(created.id);
            patchExportDom(created);
          }
        }
        syncPolling();
        await loadHealth();
      }
    }
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
  }
}

function switchSettingsTab(tabName) {
  document.querySelectorAll(".settings-tab").forEach((el) => {
    el.classList.toggle("active", el.dataset.settingsTab === tabName);
  });
  document.querySelectorAll(".settings-section").forEach((el) => {
    el.classList.toggle("active", el.id === `settings-sec-${tabName}`);
  });
}

const RCLONE_SUBPATHS_KEY = "drivearr_rclone_subpaths";

function splitRemoteRoot(rawValue) {
  const val = String(rawValue || "").trim().replace(/\/+$/, "");
  const colonIdx = val.indexOf(":");
  if (colonIdx <= 0) return { remote: "", subpath: "" };
  const remote = val.slice(0, colonIdx + 1);
  const subpath = val.slice(colonIdx + 1);
  return { remote, subpath };
}

function loadRemoteSubpathMap() {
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

function saveRemoteSubpathMap(map) {
  try {
    localStorage.setItem(RCLONE_SUBPATHS_KEY, JSON.stringify(map));
  } catch {
    // Ignore storage quota / privacy mode errors
  }
}

function recordRemoteSubpath(rawValue) {
  const { remote, subpath } = splitRemoteRoot(rawValue);
  if (!remote) return loadRemoteSubpathMap();
  const map = loadRemoteSubpathMap();
  map[remote] = subpath;
  saveRemoteSubpathMap(map);
  return map;
}

function initRemoteSubpathsFromSettings(data) {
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

function syncRemoteChipsActive(rawValue) {
  const row = $("#settings-remote-chips");
  if (!row) return;
  const { remote } = splitRemoteRoot(rawValue);
  row.querySelectorAll(".remote-chip").forEach((chip) => {
    chip.classList.toggle("active", Boolean(remote) && chip.dataset.remote === remote);
  });
}

function clearRcloneFoldersResult() {
  const box = $("#settings-rclone-folders");
  if (!box) return;
  box.replaceChildren();
  box.className = "settings-rclone-folders hidden";
}

function renderRemoteChips(remotes) {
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
        clearRcloneFoldersResult();
        input.focus();
      }
    });
    row.appendChild(chip);
  }
  row.classList.remove("hidden");
}

async function openSettingsModal(initialTab = "connections") {
  try {
    const data = await api("/api/settings");
    switchSettingsTab(initialTab);

    // Connections
    const rcloneMsg = data.rclone_config_exists
      ? `rclone config found at ${data.rclone_config_path}`
      : `rclone.conf not found at ${data.rclone_config_path} — mount your /config volume and add rclone.conf`;
    $("#settings-rclone-status").textContent = rcloneMsg;
    initRemoteSubpathsFromSettings(data);
    renderRemoteChips(data.rclone_remotes || []);
    $("#settings-rclone-remote").value = data.rclone_remote || "";
    syncRemoteChipsActive(data.rclone_remote || "");
    clearRcloneFoldersResult();
    $("#settings-local-root-note").textContent = `Local container mount root: ${data.local_library_root || "/media"}`;

    $("#settings-jf-status").textContent = data.jellyfin_status.authenticated
      ? `Connected: ${data.jellyfin_status.server_name || "Jellyfin"} v${data.jellyfin_status.version || "?"}`
      : `Status: ${data.jellyfin_status.error || "Not configured"}`;
    $("#settings-jellyfin-url").value = data.jellyfin_url || "";
    $("#settings-jellyfin-library-root").value = data.jellyfin_library_root || "/media";
    $("#settings-jellyfin-user-id").value = data.jellyfin_user_id || "";
    $("#settings-jf-key-badge").textContent = data.jellyfin_api_key_masked ? `(${data.jellyfin_api_key_masked})` : "(unset)";
    $("#settings-api-key").value = "";
    $("#settings-clear-jf-key").checked = false;

    $("#settings-tmdb-key-badge").textContent = data.tmdb_api_key_masked ? `(${data.tmdb_api_key_masked})` : "(unset)";
    $("#settings-tmdb-key").value = "";
    $("#settings-clear-tmdb-key").checked = false;

    // Rotation & Storage
    $("#settings-leaving-collection").value = data.leaving_soon_collection || "Leaving Soon";
    $("#settings-leaving-days").value = data.leaving_soon_days ?? 14;
    $("#settings-watched-shorten").value = data.watched_auto_shorten_days ?? 0;
    $("#settings-min-free-gib").value = data.min_free_disk_gib ?? 100;
    $("#settings-auto-evict").checked = Boolean(data.auto_evict_on_low_disk);
    $("#settings-expiry-interval").value = data.expiry_check_interval_minutes ?? 60;
    $("#settings-max-jobs").value = data.max_concurrent_jobs ?? 2;
    $("#settings-catalog-ttl").value = data.catalog_cache_ttl_seconds ?? 600;
    $("#settings-bwlimit").value = data.rclone_bwlimit || "off";

    // Notifications
    $("#settings-webhook-badge").textContent = data.webhook_url_masked ? `(${data.webhook_url_masked})` : "(unset)";
    $("#settings-webhook-url").value = "";
    $("#settings-clear-webhook").checked = false;
    $("#settings-tg-badge").textContent = data.telegram_bot_token_masked ? `(${data.telegram_bot_token_masked})` : "(unset)";
    $("#settings-tg-token").value = "";
    $("#settings-clear-tg-token").checked = false;
    $("#settings-tg-chat-id").value = data.telegram_chat_id || "";
    $("#settings-notif-status").textContent = "";

    // Authentication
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

async function testRcloneFromSettings() {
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

async function testJellyfinFromSettings() {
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

async function testNotificationFromSettings() {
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

async function saveSettings() {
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
    rclone_bwlimit: $("#settings-bwlimit").value.trim() || "off",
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
    await Promise.all([loadHealth(), loadBwLimit(), loadAuthStatus(), loadCatalog(true), loadLocalLibrary(true)]);
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "Save Settings";
  }
}

function initEvents() {
  document.querySelectorAll(".tab").forEach((el) => {
    el.addEventListener("click", () => switchTab(el.dataset.tab));
  });

  $("#catalog-type-filter").addEventListener("change", (e) => {
    const val = e.target.value;
    state.catalogType = val === "movies" ? "movie" : val;
    loadCatalog(false);
  });

  $("#status-filters").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-status]");
    if (!btn) return;
    state.catalogStatus = btn.dataset.status;
    $("#status-filters").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === btn));
    renderCatalog();
  });

  let searchTimer = null;
  $("#catalog-search").addEventListener("input", (e) => {
    state.catalogQuery = e.target.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadCatalog(false), 180);
  });

  const catalogSortEl = $("#catalog-sort");
  catalogSortEl.value = state.catalogSort;
  catalogSortEl.addEventListener("change", (e) => {
    state.catalogSort = e.target.value;
    saveSort(SORT_STORAGE_KEYS.catalog, state.catalogSort);
    renderCatalog();
  });

  const localSortEl = $("#local-sort");
  localSortEl.value = state.localSort;
  localSortEl.addEventListener("change", (e) => {
    state.localSort = e.target.value;
    saveSort(SORT_STORAGE_KEYS.local, state.localSort);
    renderLocalLibrary();
  });

  $("#show-history-toggle").addEventListener("change", (e) => {
    state.showHistory = e.target.checked;
    loadRotations();
  });

  $("#refresh-catalog-btn").addEventListener("click", async (e) => {
    if (e.shiftKey) {
      toast("Re-fetching TMDB metadata for all catalog items...");
      try {
        const res = await api("/api/metadata/refresh", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ media_type: state.catalogType || "all" }),
        });
        toast(res.message || "Refreshed metadata");
      } catch (err) {
        toast(`Metadata refresh failed: ${err.message}`, "error");
      }
    } else {
      toast("Refreshing Drive catalog...");
    }
    await loadCatalog(true);
  });

  $("#run-expiry-btn").addEventListener("click", async () => {
    const btn = $("#run-expiry-btn");
    btn.disabled = true;
    try {
      const res = await api("/api/jobs/run-expiry", { method: "POST" });
      toast(
        `Checked ${res.checked} active · Removed ${res.removed.length} expired · Leaving Soon: ${res.leaving_soon_sync.members ?? 0}`
      );
      await Promise.all([loadRotations(), loadCatalog(false), loadHealth()]);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  $("#ttl-presets").addEventListener("click", (e) => {
    const btn = e.target.closest(".preset-btn");
    if (!btn) return;
    state.ttlMode = btn.dataset.mode;
    document.querySelectorAll("#ttl-presets .preset-btn").forEach((b) => b.classList.toggle("active", b === btn));
    $("#custom-date-row").classList.toggle("hidden", state.ttlMode !== "custom");
  });

  $("#local-type-filter").addEventListener("change", (e) => {
    const val = e.target.value;
    state.localType = val === "movies" ? "movie" : val;
    loadLocalLibrary(false);
  });

  $("#local-status-filters").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-status]");
    if (!btn) return;
    state.localStatus = btn.dataset.status;
    $("#local-status-filters").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === btn));
    renderLocalLibrary();
  });

  let localSearchTimer = null;
  $("#local-search").addEventListener("input", (e) => {
    state.localQuery = e.target.value;
    clearTimeout(localSearchTimer);
    localSearchTimer = setTimeout(() => loadLocalLibrary(false), 180);
  });

  $("#refresh-local-btn").addEventListener("click", async (e) => {
    if (e.shiftKey) {
      toast("Re-fetching TMDB metadata for all local items...");
      try {
        const res = await api("/api/metadata/refresh", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ media_type: state.localType || "all" }),
        });
        toast(res.message || "Refreshed metadata");
      } catch (err) {
        toast(`Metadata refresh failed: ${err.message}`, "error");
      }
    } else {
      toast("Refreshing local library & Drive status...");
    }
    await loadLocalLibrary(true);
  });

  $("#export-post-options").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-action]");
    if (!btn) return;
    state.exportPostAction = btn.dataset.action;
    document.querySelectorAll("#export-post-options .preset-btn").forEach((b) =>
      b.classList.toggle("active", b === btn)
    );
    $("#export-ttl-section").classList.toggle("hidden", state.exportPostAction !== "keep_rotation");
  });

  $("#export-ttl-presets").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-mode]");
    if (!btn) return;
    state.exportTtlMode = btn.dataset.mode;
    document.querySelectorAll("#export-ttl-presets .preset-btn").forEach((b) =>
      b.classList.toggle("active", b === btn)
    );
    $("#export-custom-date-row").classList.toggle("hidden", state.exportTtlMode !== "custom");
  });

  $("#export-modal-close").addEventListener("click", closeExportModal);
  $("#export-cancel-btn").addEventListener("click", closeExportModal);
  $("#export-confirm-btn").addEventListener("click", confirmExportModal);
  ["export-mode-separate", "export-mode-replace", "export-mode-link"].forEach((id) => {
    const radio = $(`#${id}`);
    if (radio) {
      radio.addEventListener("change", (e) => {
        if (!e.target.checked) return;
        state.exportReplaceMode = e.target.value;
        updateExportModalModeUI();
      });
    }
  });
  const replaceSelectEl = $("#export-replace-select");
  if (replaceSelectEl) {
    replaceSelectEl.addEventListener("change", () => updateExportModalModeUI());
  }

  $("#ttl-modal-close").addEventListener("click", closeTtlModal);
  $("#ttl-cancel-btn").addEventListener("click", closeTtlModal);
  $("#ttl-confirm-btn").addEventListener("click", confirmTtlModal);

  $("#remove-modal-close").addEventListener("click", closeRemoveModal);
  $("#remove-cancel-btn").addEventListener("click", closeRemoveModal);
  $("#remove-confirm-btn").addEventListener("click", confirmRemove);

  $("#expiry-presets").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-days]");
    if (!btn) return;
    const days = Number(btn.dataset.days);
    state.expiryMode = "days";
    document.querySelectorAll("#expiry-presets .preset-btn").forEach((b) =>
      b.classList.toggle("active", b === btn)
    );
    $("#expiry-days-input").value = days;
    $("#expiry-datetime-input").value = toDatetimeLocalValue(Date.now() + days * 86400 * 1000);
  });

  $("#expiry-days-input").addEventListener("input", (e) => {
    state.expiryMode = "days";
    document.querySelectorAll("#expiry-presets .preset-btn").forEach((b) => b.classList.remove("active"));
    const days = Number(e.target.value);
    if (Number.isFinite(days) && days > 0 && days <= 3650) {
      $("#expiry-datetime-input").value = toDatetimeLocalValue(Date.now() + days * 86400 * 1000);
    }
  });

  $("#expiry-datetime-input").addEventListener("input", (e) => {
    state.expiryMode = "datetime";
    document.querySelectorAll("#expiry-presets .preset-btn").forEach((b) => b.classList.remove("active"));
    const dt = new Date(e.target.value);
    if (!Number.isNaN(dt.getTime())) {
      const diffDays = (dt.getTime() - Date.now()) / 86400000;
      $("#expiry-days-input").value = diffDays > 0 ? Number(diffDays.toFixed(1)) : "";
    }
  });

  $("#expiry-extend-30-btn").addEventListener("click", () => quickExtendExpiryModal(30));
  $("#expiry-extend-90-btn").addEventListener("click", () => quickExtendExpiryModal(90));
  $("#expiry-modal-close").addEventListener("click", closeExpiryModal);
  $("#expiry-cancel-btn").addEventListener("click", closeExpiryModal);
  $("#expiry-save-btn").addEventListener("click", saveExpiryModal);
  $("#expiry-modal").addEventListener("click", (e) => {
    if (e.target === $("#expiry-modal")) {
      closeExpiryModal();
    }
  });

  const refreshMetaModalBtn = $("#manage-refresh-metadata-btn");
  if (refreshMetaModalBtn) {
    refreshMetaModalBtn.addEventListener("click", async () => {
      const target = state.expiryTarget;
      if (!target) return;
      const refreshed = await refreshItemMetadata(target, refreshMetaModalBtn);
      if (refreshed) {
        closeExpiryModal();
      }
    });
  }

  $("#manage-pause-btn").addEventListener("click", async () => {
    const target = state.expiryTarget;
    if (!target) return;
    const btn = $("#manage-pause-btn");
    btn.disabled = true;
    try {
      closeExpiryModal();
      await togglePin(target.id, !target.pinned);
    } finally {
      btn.disabled = false;
    }
  });

  $("#manage-unmanage-btn").addEventListener("click", () => {
    const target = state.expiryTarget;
    if (!target) return;
    closeExpiryModal();
    openRemoveModal(target, "unmanage");
  });

  $("#manage-remove-btn").addEventListener("click", () => {
    const target = state.expiryTarget;
    if (!target) return;
    closeExpiryModal();
    openRemoveModal(target, "remove");
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if ($("#expiry-modal") && !$("#expiry-modal").classList.contains("hidden")) {
        closeExpiryModal();
      }
      if ($("#activity-drawer-backdrop") && !$("#activity-drawer-backdrop").classList.contains("hidden")) {
        closeActivityDrawer();
      }
    }
  });

  const activityBtn = $("#activity-drawer-btn");
  if (activityBtn) {
    activityBtn.addEventListener("click", () => {
      const backdrop = $("#activity-drawer-backdrop");
      if (backdrop && backdrop.classList.contains("hidden")) {
        openActivityDrawer();
      } else {
        closeActivityDrawer();
      }
    });
  }
  const activityClose = $("#activity-drawer-close");
  if (activityClose) {
    activityClose.addEventListener("click", closeActivityDrawer);
  }
  const activityBackdrop = $("#activity-drawer-backdrop");
  if (activityBackdrop) {
    activityBackdrop.addEventListener("click", (e) => {
      if (e.target === activityBackdrop) {
        closeActivityDrawer();
      }
    });
  }

  const settingsBtn = $("#settings-btn");
  if (settingsBtn) settingsBtn.addEventListener("click", () => openSettingsModal("connections"));
  $("#jellyfin-pill").addEventListener("click", () => openSettingsModal("connections"));
  $("#banner-config-btn").addEventListener("click", () => openSettingsModal("connections"));
  document.querySelectorAll(".settings-tab").forEach((el) => {
    el.addEventListener("click", () => switchSettingsTab(el.dataset.settingsTab));
  });
  const testRcloneBtn = $("#settings-test-rclone-btn");
  if (testRcloneBtn) testRcloneBtn.addEventListener("click", testRcloneFromSettings);
  const rcloneInput = $("#settings-rclone-remote");
  if (rcloneInput) {
    rcloneInput.addEventListener("input", (e) => {
      recordRemoteSubpath(e.target.value);
      syncRemoteChipsActive(e.target.value);
    });
  }
  const testJfBtn = $("#settings-test-jf-btn");
  if (testJfBtn) testJfBtn.addEventListener("click", testJellyfinFromSettings);
  const testNotifBtn = $("#settings-test-notif-btn");
  if (testNotifBtn) testNotifBtn.addEventListener("click", testNotificationFromSettings);
  $("#settings-modal-close").addEventListener("click", () => $("#settings-modal").classList.add("hidden"));
  $("#settings-cancel-btn").addEventListener("click", () => $("#settings-modal").classList.add("hidden"));
  $("#settings-save-btn").addEventListener("click", saveSettings);

  $("#scroll-top-btn").addEventListener("click", () => {
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
  $("#scroll-bottom-btn").addEventListener("click", () => {
    window.scrollTo({ top: document.documentElement.scrollHeight, behavior: "smooth" });
  });
  $("#bulk-select-all-btn").addEventListener("click", selectAllVisible);
  $("#bulk-clear-btn").addEventListener("click", clearSelection);
  window.addEventListener("scroll", scheduleScrollNavUpdate, { passive: true });
  window.addEventListener("resize", scheduleScrollNavUpdate, { passive: true });

  $("#logout-btn").addEventListener("click", async () => {
    const btn = $("#logout-btn");
    btn.disabled = true;
    try {
      await fetch("/api/logout", { method: "POST" });
    } finally {
      window.location.href = "/login";
    }
  });

  const bwSelect = $("#bwlimit-select");
  if (bwSelect) {
    bwSelect.addEventListener("change", async (e) => {
      const nextVal = e.target.value;
      const selLabel = e.target.selectedOptions?.[0]?.textContent || nextVal;
      try {
        await api("/api/settings/bwlimit", {
          method: "POST",
          body: JSON.stringify({ bwlimit: nextVal }),
        });
        toast(`${selLabel} saved for future transfers`);
      } catch (err) {
        toast(err.message, "error");
        await loadBwLimit();
      }
    });
  }

  $("#activity-level-filters").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-level]");
    if (!btn) return;
    state.activityLevel = btn.dataset.level;
    $("#activity-level-filters").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === btn));
    renderActivity();
  });

  $("#activity-type-filter").addEventListener("change", (e) => {
    state.activityType = e.target.value;
    loadActivity();
  });

  $("#activity-search").addEventListener("input", (e) => {
    state.activityQuery = e.target.value;
    renderActivity();
  });

  $("#refresh-activity-btn").addEventListener("click", async () => {
    await loadActivity();
  });
}

function formatLocalTimestamp(iso) {
  if (!iso) return "";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return dt.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function renderActivity() {
  const list = $("#activity-list");
  if (!list) return;
  list.innerHTML = "";

  const q = state.activityQuery.trim().toLowerCase();
  const filtered = state.activityItems.filter((row) => {
    if (state.activityLevel !== "all" && row.level !== state.activityLevel) return false;
    if (state.activityType !== "all" && row.event_type !== state.activityType) return false;
    if (q) {
      const hay = `${row.title || ""} ${row.details || ""} ${row.event_type || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const countBadge = $("#activity-tab-count");
  if (countBadge) countBadge.textContent = String(state.activityItems.length);

  if (!filtered.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "No matching activity log entries yet.";
    list.appendChild(empty);
    scheduleScrollNavUpdate();
    return;
  }

  const levelClassMap = {
    info: "badge-info",
    success: "badge-active",
    warning: "badge-warn",
    error: "badge-danger",
  };

  for (const row of filtered) {
    const el = document.createElement("div");
    el.className = "activity-row";

    const main = document.createElement("div");
    main.className = "activity-main";

    main.appendChild(makeBadge((row.level || "info").toUpperCase(), levelClassMap[row.level] || "badge-info"));
    main.appendChild(makeBadge((row.event_type || "event").toUpperCase(), "badge-local"));

    const titleEl = document.createElement("span");
    titleEl.className = "activity-title";
    titleEl.textContent = row.title || "";
    main.appendChild(titleEl);

    if (row.details) {
      const detailsEl = document.createElement("span");
      detailsEl.className = "activity-details";
      detailsEl.textContent = row.details;
      main.appendChild(detailsEl);
    }

    const timeEl = document.createElement("span");
    timeEl.className = "activity-time";
    timeEl.title = row.created_at || "";
    timeEl.textContent = formatLocalTimestamp(row.created_at);

    el.appendChild(main);
    el.appendChild(timeEl);
    list.appendChild(el);
  }
  scheduleScrollNavUpdate();
}

async function loadActivity() {
  try {
    const params = new URLSearchParams({ limit: "100" });
    if (state.activityType && state.activityType !== "all") {
      params.set("event_type", state.activityType);
    }
    const data = await api(`/api/activity?${params.toString()}`);
    state.activityItems = data.items || [];
    renderActivity();
  } catch (err) {
    toast(`Failed to load activity log: ${err.message}`, "error");
  }
}

async function loadBwLimit() {
  try {
    const data = await api("/api/settings/bwlimit");
    const bwSelect = $("#bwlimit-select");
    if (!bwSelect) return;
    const val = data.bwlimit || "off";
    const hasOption = Array.from(bwSelect.options).some((opt) => opt.value === val);
    if (!hasOption) {
      const customOpt = document.createElement("option");
      customOpt.value = val;
      customOpt.textContent = `Speed: ${val}`;
      bwSelect.appendChild(customOpt);
    }
    bwSelect.value = val;
  } catch (_) {
    // Protected API handler manages redirects cleanly.
  }
}

async function loadAuthStatus() {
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

async function init() {
  initEvents();
  scheduleScrollNavUpdate();
  await Promise.all([
    loadAuthStatus(),
    loadBwLimit(),
    loadHealth(),
    loadRotations(),
    loadCatalog(false),
    loadLocalLibrary(false),
    loadActivity(),
  ]);
}

init();
