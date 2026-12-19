import { api } from "./api.js";
import {
  $,
  appendTitleAndYear,
  buildJellyfinItemUrl,
  catalogCardId,
  closeOverflowMenu,
  createCardCheckbox,
  createGridMetaLine,
  createOverflowMenu,
  createPosterThumb,
  createProgressBox,
  formatBytes,
  formatCountdown,
  formatDate,
  formatProgressLine,
  localCardId,
  makeBadge,
  makeButton,
  makeLinkButton,
  remoteProviderName,
  remoteProviderShortName,
  scheduleScrollNavUpdate,
  setEmptyState,
  sortItems,
  toast,
} from "./dom.js";
import { state, ui } from "./state.js";

export async function loadRotations() {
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

export function updateLocalSummaryBar() {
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

export function renderRotations() {
  updateLocalSummaryBar();
  renderLocalLibrary();
}

export function patchJobDom(job) {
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

export async function loadLocalLibrary(forceRefresh = false) {
  const list = $("#local-list");
  if (!state.localItems.length || forceRefresh) {
    setEmptyState(list, `Scanning local library & comparing with ${remoteProviderName()}...`);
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

export function buildUnifiedLocalItems() {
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
      jellyfin_item_id: item.jellyfin_item_id || (resolvedRot ? resolvedRot.jellyfin_item_id : null),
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

export function renderLocalLibrary() {
  closeOverflowMenu();
  const list = $("#local-list");
  list.innerHTML = "";
  const isGrid = state.localViewMode === "grid";
  const showThumbs = state.localShowThumbs;
  list.classList.toggle("grid-view", isGrid);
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
      if (state.localStatus === "similar_match") {
        return !rot && item.drive_status === "on_drive_similar";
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

    const watchId = !item._fromRotationOnly ? (item.jellyfin_item_id || (rot && rot.jellyfin_item_id)) : null;
    const watchUrl = watchId ? buildJellyfinItemUrl(watchId) : null;
    appendTitleAndYear(titleRow, item.display_title, item.production_year, isGrid ? watchUrl : null, {
      includeYear: !isGrid,
    });

    if (!isGrid) {
      if (item.size_bytes > 0) {
        const sizeBadge = makeBadge(formatBytes(item.size_bytes), "badge-size");
        sizeBadge.dataset.role = "size-badge";
        titleRow.appendChild(sizeBadge);
      }
      if (item.quality_tag) {
        titleRow.appendChild(makeBadge(item.quality_tag, "badge-quality"));
      }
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
        driveBadge.addEventListener("click", () => ui.openExpiryModal(rot));
      }
    } else if (item.drive_status === "on_drive_exact") {
      driveBadge.className = "badge badge-active";
      driveBadge.textContent = isGrid ? "Backed Up" : "Backed Up · Kept Local";
    } else if (item.drive_status === "on_drive_similar") {
      driveBadge.className = "badge badge-warn";
      driveBadge.textContent = isGrid ? "Similar Match" : `Similar on ${remoteProviderShortName()}`;
    } else {
      driveBadge.className = "badge badge-local";
      driveBadge.textContent = "Local Only";
    }
    if (!isGrid) {
      titleRow.appendChild(driveBadge);
      if (rot && rot.played) {
        const watchedBadge = makeBadge("Watched", "badge-watched");
        watchedBadge.title = rot.last_played_at
          ? `Watched on ${formatDate(rot.last_played_at)}`
          : "Watched in Jellyfin";
        titleRow.appendChild(watchedBadge);
      }
    }

    main.appendChild(titleRow);

    if (isGrid) {
      main.appendChild(
        createGridMetaLine({
          year: item.production_year,
          sizeBytes: item.size_bytes,
          qualityTag: item.quality_tag,
          mediaType: item.media_type,
          watched: Boolean(rot && rot.played),
          watchedTitle: rot && rot.last_played_at
            ? `Watched on ${formatDate(rot.last_played_at)}`
            : "Watched in Jellyfin",
        })
      );
    } else {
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
        parts.push(`${remoteProviderShortName()}: ${item.matched_drive_folders.join(", ")}`);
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
        ov.title = item.overview;
        ov.addEventListener("click", () => {
          ov.classList.toggle("expanded");
        });
        main.appendChild(ov);
      }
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
        if (watchUrl) {
          actions.appendChild(makeLinkButton("Watch", "btn-watch btn-sm", watchUrl, "Watch in Jellyfin"));
        }
        const manageBtn = makeButton("Manage", "btn-secondary btn-sm", () => ui.openExpiryModal(rot));
        manageBtn.title = "Manage expiration and lifecycle actions";
        actions.appendChild(manageBtn);
        actions.appendChild(
          createOverflowMenu(
            [
              {
                label: "Refresh Metadata",
                title: `Refresh TMDB metadata & poster for "${item.folder_name}"`,
                onClick: () => ui.refreshItemMetadata(item, null),
              },
              {
                label: rot.pinned ? "Resume Expiry" : "Pause Expiry",
                title: rot.pinned ? "Resume automatic expiration" : "Pause automatic expiration",
                onClick: () => ui.togglePin(rot.id, !rot.pinned),
              },
              {
                label: "Unmanage (Keep Local)",
                title: "Stop rotating and keep local files on disk",
                onClick: () => ui.openRemoveModal(rot, "unmanage"),
              },
              { type: "divider" },
              {
                label: "Delete Local Copy",
                danger: true,
                title: "Verify remote backup and delete local copy",
                onClick: () => ui.openRemoveModal(rot, "remove"),
              },
            ],
            item.display_title
          )
        );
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
      const isBackedUp =
        item.drive_status === "on_drive_exact" ||
        item.drive_status === "on_drive_similar" ||
        (Array.isArray(item.drive_matches) && item.drive_matches.length > 0);
      actions.appendChild(
        makeButton("Retry", "btn-primary btn-sm", () => retryJob("export", exp.id))
      );
      actions.appendChild(
        makeButton(isBackedUp ? "Manage" : "Export", "btn-secondary btn-sm", () => ui.openExportModal(item))
      );
      const overflowEntries = [];
      if (watchUrl) {
        overflowEntries.push({
          label: "Watch in Jellyfin",
          href: watchUrl,
          title: "Watch in Jellyfin",
        });
      }
      if (isBackedUp) {
        overflowEntries.push({
          label: `Re-upload to ${remoteProviderName()}`,
          title: `Upload local copy to replace existing ${remoteProviderName()} folder`,
          onClick: () => ui.openExportModal(item, { initialMode: "replace" }),
        });
      }
      overflowEntries.push({
        label: "Refresh Metadata",
        title: `Refresh TMDB metadata & poster for "${item.folder_name}"`,
        onClick: () => ui.refreshItemMetadata(item, null),
      });
      actions.appendChild(createOverflowMenu(overflowEntries, item.display_title));
    } else {
      const isBackedUp =
        item.drive_status === "on_drive_exact" ||
        item.drive_status === "on_drive_similar" ||
        (Array.isArray(item.drive_matches) && item.drive_matches.length > 0);
      if (watchUrl) {
        actions.appendChild(makeLinkButton("Watch", "btn-watch btn-sm", watchUrl, "Watch in Jellyfin"));
      }
      if (isBackedUp) {
        const manageBtn = makeButton("Manage", "btn-secondary btn-sm", () => ui.openExportModal(item));
        manageBtn.title = `Link existing ${remoteProviderName()} copy or manage local files`;
        actions.appendChild(manageBtn);
        actions.appendChild(
          createOverflowMenu(
            [
              {
                label: `Re-upload to ${remoteProviderName()}`,
                title: `Upload local copy to replace existing ${remoteProviderName()} folder`,
                onClick: () => ui.openExportModal(item, { initialMode: "replace" }),
              },
              {
                label: "Refresh Metadata",
                title: `Refresh TMDB metadata & poster for "${item.folder_name}"`,
                onClick: () => ui.refreshItemMetadata(item, null),
              },
            ],
            item.display_title
          )
        );
      } else {
        actions.appendChild(
          makeButton("Export", "btn-primary btn-sm", () => ui.openExportModal(item))
        );
        actions.appendChild(
          createOverflowMenu(
            [
              {
                label: "Refresh Metadata",
                title: `Refresh TMDB metadata & poster for "${item.folder_name}"`,
                onClick: () => ui.refreshItemMetadata(item, null),
              },
            ],
            item.display_title
          )
        );
      }
    }

    card.appendChild(createCardCheckbox(itemKeyForTab("local", item), card, item.display_title));
    if (isGrid) {
      const posterEl = createPosterThumb(item.poster_url, item.media_type, item.display_title, true);
      posterEl.appendChild(driveBadge);
      card.appendChild(posterEl);
    } else if (showThumbs) {
      card.appendChild(createPosterThumb(item.poster_url, item.media_type, item.display_title, true));
    }
    card.appendChild(main);
    card.appendChild(actions);
    list.appendChild(card);
  }
  updateBulkBar();
  scheduleScrollNavUpdate();
}

export function patchExportDom(job) {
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

export async function pollJobs() {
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
        ui.loadCatalog(false),
        loadLocalLibrary(false),
        ui.loadHealth(),
      ]);
    }
  } catch (err) {
    // Keep polling quietly on transient network hiccups
  } finally {
    state.pollInFlight = false;
  }
}

export function syncPolling() {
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

export async function cancelJob(kind, id) {
  try {
    await api(`/api/jobs/${id}/cancel?kind=${encodeURIComponent(kind)}`, { method: "POST" });
    toast(kind === "rotation" ? "Import cancelled & partial files removed" : "Export cancelled");
    await Promise.all([loadRotations(), ui.loadCatalog(false), loadLocalLibrary(false), ui.loadHealth()]);
  } catch (err) {
    toast(err.message, "error");
    await Promise.all([loadRotations(), loadLocalLibrary(false)]);
  }
}

export async function retryJob(kind, id) {
  try {
    await api(`/api/jobs/${id}/retry?kind=${encodeURIComponent(kind)}`, { method: "POST" });
    toast(kind === "rotation" ? "Import re-queued" : "Export re-queued");
    await Promise.all([loadRotations(), ui.loadCatalog(false), loadLocalLibrary(false), ui.loadHealth()]);
  } catch (err) {
    toast(err.message, "error");
  }
}

export async function dismissHistory(id) {
  try {
    await api(`/api/rotations/${id}/history`, { method: "DELETE" });
    await loadRotations();
  } catch (err) {
    toast(err.message, "error");
  }
}

export function itemKeyForTab(tabName, item) {
  if (tabName === "catalog") return item.remote_path;
  if (item.local_path) return item.local_path;
  return item.rotation ? `rot:${item.rotation.id}` : item.folder_name;
}

export function getSelectedItemsForActiveTab() {
  const tab = state.activeTab;
  const visible = state.visibleItems[tab] || [];
  return visible.filter((item) => state.selectedKeys.has(itemKeyForTab(tab, item)));
}

export function clearSelection() {
  state.selectedKeys.clear();
  document.querySelectorAll(".card-select-checkbox").forEach((cb) => {
    cb.checked = false;
  });
  document.querySelectorAll(".item-card.selected").forEach((card) => {
    card.classList.remove("selected");
  });
  updateBulkBar();
}

export function selectAllVisible() {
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

export function updateBulkBar() {
  const bar = $("#bulk-bar");
  const countEl = $("#bulk-count");
  const actionsEl = $("#bulk-actions");
  if (!bar || !countEl || !actionsEl) return;

  const selected = getSelectedItemsForActiveTab();
  document.body.classList.toggle("has-selection", selected.length > 0);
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
          ui.openBulkExportModal(exportable)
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
          ui.openBulkUnmanageModal(activeRots)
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

export async function runBulkImport(selected) {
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
  await Promise.all([loadRotations(), ui.loadCatalog(false), loadLocalLibrary(false), ui.loadHealth()]);
}

export async function runBulkExtend(selected, days) {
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
  await Promise.all([loadRotations(), ui.loadCatalog(false), loadLocalLibrary(false)]);
}

export function switchTab(tabName) {
  closeOverflowMenu();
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
  if (ui.syncTabPrefs) {
    ui.syncTabPrefs(tabName);
  }
  scheduleScrollNavUpdate();
}
