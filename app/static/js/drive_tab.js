import { api } from "./api.js";
import {
  $,
  appendTitleAndYear,
  buildJellyfinItemUrl,
  catalogCardId,
  closeOverflowMenu,
  copyTextToClipboard,
  createCardCheckbox,
  createGridMetaLine,
  createOverflowMenu,
  createPosterThumb,
  createProgressBox,
  formatBytes,
  formatCountdown,
  formatDate,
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

export async function loadCatalog(forceRefresh = false) {
  const list = $("#catalog-list");
  if (!state.catalogItems.length || forceRefresh) {
    setEmptyState(list, `Loading ${remoteProviderName()} catalog...`);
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

export function renderCatalog() {
  closeOverflowMenu();
  const list = $("#catalog-list");
  list.innerHTML = "";
  const isGrid = state.catalogViewMode === "grid";
  const showThumbs = state.catalogShowThumbs;
  list.classList.toggle("grid-view", isGrid);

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
    ui.updateBulkBar();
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

    const hasLocalForWatch =
      item.local_status === "unmanaged_exact" ||
      item.local_status === "unmanaged_similar" ||
      (item.local_status === "managed" && item.rotation && item.rotation.status === "active");
    const watchId = hasLocalForWatch
      ? item.jellyfin_item_id || (item.rotation && item.rotation.jellyfin_item_id)
      : null;
    const watchUrl = watchId ? buildJellyfinItemUrl(watchId) : null;

    appendTitleAndYear(titleRow, item.display_title, item.production_year, isGrid ? watchUrl : null, {
      includeYear: !isGrid,
    });

    if (!isGrid) {
      titleRow.appendChild(
        makeBadge(item.media_type === "movie" ? "Movie" : "TV Show", item.media_type === "movie" ? "badge-movie" : "badge-tv")
      );

      if (item.size_bytes > 0) {
        titleRow.appendChild(makeBadge(formatBytes(item.size_bytes), "badge-size"));
      } else if (item.file_count === 0) {
        titleRow.appendChild(makeBadge("Empty (0 B)", "badge-warn"));
      }
      if (item.duplicate_count > 1) {
        const dupBadge = makeBadge(`${item.duplicate_count} copies on ${remoteProviderShortName()}`, "badge-warn");
        if (item.duplicate_siblings && item.duplicate_siblings.length) {
          dupBadge.title = `Other copies on ${remoteProviderName()}: ${item.duplicate_siblings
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
        statusBadge.textContent = isGrid ? "Paused" : "In Rotation · Expiry Paused";
      } else {
        const cls = item.rotation.leaving_soon ? "badge-warn" : "badge-active";
        statusBadge.className = `badge ${cls}`;
        statusBadge.textContent = isGrid
          ? (item.rotation.leaving_soon ? `Leaving Soon · ${formatCountdown(item.rotation)}` : formatCountdown(item.rotation))
          : `In Rotation · ${formatCountdown(item.rotation)}`;
      }
    } else if (item.local_status === "unmanaged_exact") {
      statusBadge.className = "badge badge-local";
      statusBadge.textContent = "Already Local";
    } else if (item.local_status === "unmanaged_similar") {
      statusBadge.className = "badge badge-local";
      statusBadge.textContent = isGrid ? "Similar Local" : "Similar Local Match";
    } else {
      statusBadge.classList.add("hidden");
    }
    if (!isGrid) {
      titleRow.appendChild(statusBadge);
    }

    main.appendChild(titleRow);

    if (isGrid) {
      main.appendChild(
        createGridMetaLine({
          year: item.production_year,
          sizeBytes: item.size_bytes,
          emptyLabel: item.file_count === 0 ? "Empty" : "",
          qualityTag: item.quality_tag,
          mediaType: item.media_type,
          watched: Boolean(item.rotation && item.rotation.played),
          watchedTitle: item.rotation && item.rotation.last_played_at
            ? `Watched on ${formatDate(item.rotation.last_played_at)}`
            : "Watched in Jellyfin",
        })
      );
    } else {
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
        ov.title = item.overview;
        ov.addEventListener("click", () => {
          ov.classList.toggle("expanded");
        });
        main.appendChild(ov);
      }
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

    const hasVideo = Boolean(item.has_video || Number(item.video_count || 0) > 0);
    const providerFull = remoteProviderName();
    const buildOverflow = ({ includeStream = false, extraEntries = [] } = {}) => {
      const entries = [...extraEntries];
      if (includeStream && hasVideo) {
        entries.push({
          label: "Stream",
          title: `Stream "${item.folder_name}" directly from ${providerFull}`,
          onClick: (_ev, triggerBtn) => openStreamPopover(item, triggerBtn),
        });
      }
      entries.push(
        {
          label: "Refresh Metadata",
          title: `Refresh TMDB metadata & poster for "${item.folder_name}"`,
          onClick: () => refreshItemMetadata(item, null),
        },
        {
          label: "Rename",
          title: `Rename "${item.folder_name}" on ${providerFull}`,
          onClick: () => renameCatalogFolder(item, null),
        },
        { type: "divider" },
        {
          label: "Delete",
          danger: true,
          title: `Permanently delete "${item.folder_name}" from ${providerFull}`,
          onClick: () => deleteCatalogFolder(item, null),
        }
      );
      return createOverflowMenu(entries, item.display_title);
    };

    if (item.local_status === "managed") {
      if (item.rotation && item.rotation.status === "active") {
        if (watchUrl) {
          actions.appendChild(makeLinkButton("Watch", "btn-watch btn-sm", watchUrl, "Watch in Jellyfin"));
        }
        actions.appendChild(
          makeButton("Manage", "btn-secondary btn-sm", () => ui.openExpiryModal(item.rotation))
        );
      } else {
        actions.appendChild(
          makeButton("Manage", "btn-secondary btn-sm", () => ui.switchTab("local"))
        );
      }
      if (isImporting) {
        actions.appendChild(
          makeButton("Cancel", "btn-danger btn-sm", () => ui.cancelJob("rotation", item.rotation.id))
        );
      } else {
        actions.appendChild(buildOverflow({ includeStream: true }));
      }
    } else if (item.local_status === "unmanaged_exact") {
      if (watchUrl) {
        actions.appendChild(makeLinkButton("Watch", "btn-watch btn-sm", watchUrl, "Watch in Jellyfin"));
      }
      actions.appendChild(
        makeButton("Add to Rotation", "btn-secondary btn-sm", () =>
          ui.openTtlModal({ mode: "adopt", item, localFolderName: item.matched_local_folders[0] })
        )
      );
      actions.appendChild(buildOverflow({ includeStream: true }));
    } else if (item.local_status === "unmanaged_similar") {
      if (watchUrl) {
        actions.appendChild(makeLinkButton("Watch", "btn-watch btn-sm", watchUrl, "Watch in Jellyfin"));
        actions.appendChild(
          makeButton("Adopt Local", "btn-secondary btn-sm", () =>
            ui.openTtlModal({ mode: "adopt", item, localFolderName: item.matched_local_folders[0] })
          )
        );
        actions.appendChild(
          buildOverflow({
            includeStream: true,
            extraEntries: [
              {
                label: `Import from ${providerFull}`,
                title: `Import "${item.folder_name}" from ${providerFull}`,
                onClick: () => ui.openTtlModal({ mode: "import", item }),
              },
            ],
          })
        );
      } else {
        actions.appendChild(
          makeButton("Adopt Local", "btn-secondary btn-sm", () =>
            ui.openTtlModal({ mode: "adopt", item, localFolderName: item.matched_local_folders[0] })
          )
        );
        actions.appendChild(
          makeButton("Import", "btn-primary btn-sm", () => ui.openTtlModal({ mode: "import", item }))
        );
        actions.appendChild(buildOverflow({ includeStream: true }));
      }
    } else {
      actions.appendChild(
        makeButton("Import", "btn-primary btn-sm", () => ui.openTtlModal({ mode: "import", item }))
      );
      if (hasVideo) {
        const streamBtn = makeButton("Stream", "btn-stream btn-sm", (e) => {
          e.preventDefault();
          e.stopPropagation();
          openStreamPopover(item, streamBtn);
        });
        streamBtn.title = `Stream "${item.folder_name}" directly from ${providerFull}`;
        actions.appendChild(streamBtn);
      }
      actions.appendChild(buildOverflow({ includeStream: false }));
    }

    card.appendChild(createCardCheckbox(item.remote_path, card, item.display_title));
    if (isGrid) {
      const posterEl = createPosterThumb(item.poster_url, item.media_type, item.display_title, true);
      posterEl.appendChild(statusBadge);
      card.appendChild(posterEl);
    } else if (showThumbs) {
      card.appendChild(createPosterThumb(item.poster_url, item.media_type, item.display_title, true));
    }
    card.appendChild(main);
    card.appendChild(actions);
    list.appendChild(card);
  }
  ui.updateBulkBar();
  scheduleScrollNavUpdate();
}

let activeStreamPopover = null;
let cleanupStreamListeners = null;

export function closeStreamPopover() {
  if (cleanupStreamListeners) {
    cleanupStreamListeners();
    cleanupStreamListeners = null;
  }
  if (activeStreamPopover) {
    activeStreamPopover.remove();
    activeStreamPopover = null;
  }
}

function positionStreamPopover(pop, anchorEl) {
  const rect = anchorEl.getBoundingClientRect();
  const popRect = pop.getBoundingClientRect();
  const margin = 10;
  let left = rect.right - popRect.width;
  if (left < margin) left = margin;
  if (left + popRect.width > window.innerWidth - margin) {
    left = Math.max(margin, window.innerWidth - popRect.width - margin);
  }
  let top = rect.bottom + 6;
  if (top + popRect.height > window.innerHeight - margin) {
    top = Math.max(margin, rect.top - popRect.height - 6);
  }
  pop.style.left = `${Math.round(left)}px`;
  pop.style.top = `${Math.round(top)}px`;
}

export async function openStreamPopover(item, anchorBtn) {
  const wasSameAnchor = activeStreamPopover && activeStreamPopover.dataset.remotePath === item.remote_path;
  closeStreamPopover();
  if (wasSameAnchor) return;

  const pop = document.createElement("div");
  pop.className = "stream-popover";
  pop.dataset.remotePath = item.remote_path;
  pop.setAttribute("role", "dialog");
  pop.setAttribute("aria-label", `Stream ${item.display_title}`);

  const header = document.createElement("div");
  header.className = "stream-popover-header";
  const titleEl = document.createElement("strong");
  titleEl.textContent = item.display_title || item.folder_name;
  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "icon-btn";
  closeBtn.textContent = "×";
  closeBtn.setAttribute("aria-label", "Close");
  closeBtn.addEventListener("click", closeStreamPopover);
  header.appendChild(titleEl);
  header.appendChild(closeBtn);

  const body = document.createElement("div");
  body.className = "stream-popover-body";
  const statusLine = document.createElement("div");
  statusLine.className = "stream-popover-status";
  statusLine.textContent = "Preparing stream URLs...";
  body.appendChild(statusLine);

  pop.appendChild(header);
  pop.appendChild(body);
  document.body.appendChild(pop);
  activeStreamPopover = pop;
  positionStreamPopover(pop, anchorBtn);

  const onDocClick = (e) => {
    if (!pop.contains(e.target) && e.target !== anchorBtn) {
      closeStreamPopover();
    }
  };
  const onKeyDown = (e) => {
    if (e.key === "Escape") closeStreamPopover();
  };
  const onWindowChange = () => closeStreamPopover();

  document.addEventListener("click", onDocClick);
  document.addEventListener("keydown", onKeyDown);
  window.addEventListener("resize", onWindowChange);
  cleanupStreamListeners = () => {
    document.removeEventListener("click", onDocClick);
    document.removeEventListener("keydown", onKeyDown);
    window.removeEventListener("resize", onWindowChange);
  };

  try {
    const data = await api(`/api/drive/stream-info?remote_path=${encodeURIComponent(item.remote_path)}`);
    if (activeStreamPopover !== pop) return;
    body.replaceChildren();

    const files = Array.isArray(data.files) ? data.files : [];
    if (!files.length) {
      statusLine.textContent = "No video files found.";
      body.appendChild(statusLine);
      positionStreamPopover(pop, anchorBtn);
      return;
    }

    if (files.length === 1) {
      const f = files[0];
      const meta = document.createElement("div");
      meta.className = "stream-popover-meta";
      meta.textContent = `${f.filename || f.name} · ${formatBytes(f.size)}`;
      body.appendChild(meta);

      const actionCol = document.createElement("div");
      actionCol.className = "stream-popover-actions";

      const iinaLink = makeLinkButton("Open in IINA", "btn-primary btn-sm", f.iina_url);
      iinaLink.removeAttribute("target");
      iinaLink.removeAttribute("rel");
      actionCol.appendChild(iinaLink);

      actionCol.appendChild(
        makeButton("Copy Stream URL", "btn-secondary btn-sm", async () => {
          const copied = await copyTextToClipboard(f.stream_url);
          toast(copied ? "Copied signed stream URL" : "Clipboard copy failed", copied ? "ok" : "error");
          if (copied) closeStreamPopover();
        })
      );

      const m3uLink = makeLinkButton("Download .m3u", "btn-outline btn-sm", data.playlist_url);
      m3uLink.setAttribute("download", "");
      m3uLink.removeAttribute("target");
      actionCol.appendChild(m3uLink);

      body.appendChild(actionCol);
    } else {
      const topRow = document.createElement("div");
      topRow.className = "stream-popover-actions";
      const m3uLink = makeLinkButton(
        `Download .m3u (${files.length} episodes)`,
        "btn-primary btn-sm",
        data.playlist_url
      );
      m3uLink.setAttribute("download", "");
      m3uLink.removeAttribute("target");
      topRow.appendChild(m3uLink);
      body.appendChild(topRow);

      const epList = document.createElement("div");
      epList.className = "stream-episode-list";
      for (const f of files) {
        const epRow = document.createElement("div");
        epRow.className = "stream-episode-row";

        const epName = document.createElement("div");
        epName.className = "stream-episode-name";
        epName.textContent = f.name;
        epName.title = `${f.name} (${formatBytes(f.size)})`;

        const epBtns = document.createElement("div");
        epBtns.className = "stream-episode-btns";
        const iinaLink = makeLinkButton("IINA", "btn-watch btn-sm", f.iina_url, `Open ${f.name} in IINA`);
        iinaLink.removeAttribute("target");
        iinaLink.removeAttribute("rel");
        epBtns.appendChild(iinaLink);
        epBtns.appendChild(
          makeButton("Copy", "btn-outline btn-sm", async () => {
            const copied = await copyTextToClipboard(f.stream_url);
            toast(copied ? `Copied URL for ${f.filename || f.name}` : "Clipboard copy failed", copied ? "ok" : "error");
          })
        );

        epRow.appendChild(epName);
        epRow.appendChild(epBtns);
        epList.appendChild(epRow);
      }
      body.appendChild(epList);
    }
    positionStreamPopover(pop, anchorBtn);
  } catch (err) {
    if (activeStreamPopover !== pop) return;
    statusLine.className = "stream-popover-error";
    statusLine.textContent = err.message || "Failed to generate stream link";
    body.replaceChildren(statusLine);
    positionStreamPopover(pop, anchorBtn);
  }
}

export function normalizeCatalogGroupTitle(raw) {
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

export function resolveCatalogGroupYear(item) {
  const py = Number(item.production_year);
  if (Number.isInteger(py) && py >= 1900 && py <= 2099) return py;
  const m = String(item.folder_name || "").match(/\b(19\d{2}|20\d{2})\b/);
  return m ? Number(m[1]) : null;
}

export function recomputeCatalogDuplicates() {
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

export function syncLocalMatchesForCatalogChange(mediaType, oldFolderName, newFolderName = null, newQualityTag = null) {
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

export function renderCatalogPreservingScroll() {
  const savedScrollY = Number(window.scrollY || 0);
  recomputeCatalogDuplicates();
  renderCatalog();
  if (state.localItems.length) {
    ui.renderLocalLibrary();
  }
  if (typeof window.scrollTo === "function") {
    window.scrollTo(0, savedScrollY);
    window.requestAnimationFrame(() => window.scrollTo(0, savedScrollY));
  }
}

export async function renameCatalogFolder(item, btn = null) {
  const providerFull = remoteProviderName();
  const input = window.prompt(`Rename folder on ${providerFull}:`, item.folder_name);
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
    toast(`Renamed ${providerFull} folder to "${newName}"`);
    ui.loadRotations();
    ui.loadActivity();
  } catch (err) {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origText;
    }
    toast(err.message || `Failed to rename ${providerFull} folder`, "error");
  }
}

export async function deleteCatalogFolder(item, btn = null) {
  const providerFull = remoteProviderName();
  const sizeText = item.size_bytes > 0 ? formatBytes(item.size_bytes) : "0 B";
  const fileCount = Number(item.file_count || 0);
  const confirmed = window.confirm(
    `Permanently delete '${item.folder_name}' (${sizeText}, ${fileCount} files) from ${providerFull}? This cannot be undone.`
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

    toast(`Deleted '${item.folder_name}' from ${providerFull}`);
    ui.loadActivity();
  } catch (err) {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origText;
    }
    toast(err.message || `Failed to delete ${providerFull} folder`, "error");
  }
}

export function applyRefreshedMetadataToList(items, refreshed) {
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

export async function refreshItemMetadata(item, btn = null) {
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
    ui.renderLocalLibrary();
    ui.updateLocalSummaryBar();

    if (typeof window.scrollTo === "function") {
      window.scrollTo(0, savedScrollY);
      window.requestAnimationFrame(() => window.scrollTo(0, savedScrollY));
    }

    toast(`Refreshed metadata for "${refreshed.metadata_title || item.folder_name}"`);
    ui.loadActivity();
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
