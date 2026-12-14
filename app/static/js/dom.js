import { state, ui } from "./state.js";

export const $ = (sel) => document.querySelector(sel);

export function remoteProviderName() {
  return state.remoteProvider || "Cloud";
}

export function remoteProviderShortName() {
  return state.remoteProviderShort || "Cloud";
}

export function applyRemoteProviderLabels() {
  const full = remoteProviderName();
  const short = remoteProviderShortName();

  const catalogTab = $("#catalog-tab-btn") || document.querySelector('.tab[data-tab="catalog"]');
  const catalogTabLabel = $("#catalog-tab-label");
  if (catalogTabLabel) catalogTabLabel.textContent = short;
  if (catalogTab) {
    catalogTab.title = state.rcloneRemote ? `${full} (${state.rcloneRemote})` : full;
  }

  const catalogSearch = $("#catalog-search");
  if (catalogSearch) catalogSearch.placeholder = `Search ${full} movies & TV...`;

  const refreshLocalBtn = $("#refresh-local-btn");
  if (refreshLocalBtn) {
    refreshLocalBtn.title = `Refresh local library & ${full} status (Shift+Click to re-fetch all metadata)`;
  }

  const refreshCatalogBtn = $("#refresh-catalog-btn");
  if (refreshCatalogBtn) {
    refreshCatalogBtn.title = `Refresh ${full} catalog (Shift+Click to re-fetch all metadata)`;
    refreshCatalogBtn.setAttribute("aria-label", `Refresh ${full} catalog`);
  }

  const renameOpt = document.querySelector('#activity-type-filter option[value="rename"]');
  if (renameOpt) renameOpt.textContent = `${short} Rename`;

  const exportTitle = $("#export-modal-title");
  if (exportTitle) exportTitle.textContent = `Export to ${full}`;

  const exportMatchesTitle = $("#export-matches-title");
  if (exportMatchesTitle) exportMatchesTitle.textContent = `Existing ${full} matches found:`;

  const exportReplaceLabel = $("#export-mode-replace-label");
  if (exportReplaceLabel) exportReplaceLabel.textContent = `Replace existing ${full} folder`;

  const exportLinkLabel = $("#export-mode-link-label");
  if (exportLinkLabel) exportLinkLabel.textContent = `Link existing ${full} copy (skip upload)`;
}

export function formatBytes(bytes) {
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

export function formatSpeed(bps) {
  if (!bps || bps <= 0) return "0 B/s";
  return `${formatBytes(bps)}/s`;
}

export function formatEta(seconds) {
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

export function formatProgressLine(p) {
  if (!p) return "Starting rclone copy...";
  const done = formatBytes(p.bytes_transferred || 0);
  const total = formatBytes(p.total_bytes || 0);
  const pct = Number(p.percent || 0).toFixed(0);
  const spd = formatSpeed(p.speed_bps || 0);
  const eta = formatEta(p.eta_seconds);
  return `${done} / ${total} · ${pct}% · ${spd} · ETA ${eta}`;
}

export function formatDate(iso) {
  if (!iso) return "No expiry";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return dt.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

export function formatCountdown(item) {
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

export function formatLocalTimestamp(iso) {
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

export function toast(message, kind = "ok") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  $("#toast-container").appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

export async function copyTextToClipboard(text) {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (_) {
      // Fallback for insecure HTTP contexts (e.g. LAN IP)
    }
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } finally {
    ta.remove();
  }
  return ok;
}

export function makeBadge(text, cls = "") {
  const span = document.createElement("span");
  span.className = `badge ${cls}`.trim();
  span.textContent = text;
  return span;
}

export function makeButton(label, cls, onClick) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = `btn ${cls}`.trim();
  btn.textContent = label;
  btn.addEventListener("click", onClick);
  return btn;
}

export function makeLinkButton(label, cls, href, titleText = "") {
  const link = document.createElement("a");
  link.className = `btn ${cls}`.trim();
  link.href = href;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.textContent = label;
  if (titleText) link.title = titleText;
  return link;
}

export function buildJellyfinItemUrl(itemId) {
  if (!itemId) return null;
  const rawPub = String(state.jellyfinPublicUrl || "").trim().replace(/\/+$/, "");
  const safePub = /^https?:\/\//i.test(rawPub) ? rawPub : "";
  const base = safePub || `${window.location.protocol}//${window.location.hostname}:8096`;
  let url = `${base}/web/index.html#!/details?id=${encodeURIComponent(String(itemId))}`;
  if (state.jellyfinServerId) {
    url += `&serverId=${encodeURIComponent(String(state.jellyfinServerId))}`;
  }
  return url;
}

export function createPosterThumb(posterUrl, mediaType, title, showImage = true) {
  const wrap = document.createElement("div");
  wrap.className = "item-poster";

  const fallback = document.createElement("div");
  fallback.className = "poster-fallback";
  fallback.textContent = mediaType === "tv" ? "TV" : "MOV";
  wrap.appendChild(fallback);

  if (showImage && posterUrl) {
    const img = document.createElement("img");
    img.src = posterUrl;
    img.alt = `${title || "Media"} poster`;
    img.loading = "lazy";
    img.decoding = "async";
    img.addEventListener("load", () => {
      img.classList.add("loaded");
      fallback.classList.add("hidden");
    });
    img.addEventListener("error", () => {
      img.remove();
    });
    wrap.appendChild(img);
  }
  return wrap;
}

export function appendTitleAndYear(titleRow, title, year, watchUrl = null, { includeYear = true } = {}) {
  let titleEl;
  if (watchUrl) {
    titleEl = document.createElement("a");
    titleEl.className = "item-title item-title-link";
    titleEl.href = watchUrl;
    titleEl.target = "_blank";
    titleEl.rel = "noopener noreferrer";
    titleEl.title = `${title} — Watch in Jellyfin`;
  } else {
    titleEl = document.createElement("span");
    titleEl.className = "item-title";
    titleEl.title = title;
  }
  titleEl.textContent = title;
  titleRow.appendChild(titleEl);

  if (includeYear && year) {
    const yearEl = document.createElement("span");
    yearEl.className = "item-year";
    yearEl.textContent = `(${year})`;
    titleRow.appendChild(yearEl);
  }
}

export function createGridMetaLine(
  { year = null, sizeBytes = 0, emptyLabel = "", qualityTag = null, mediaType = "movie", watched = false, watchedTitle = "" } = {}
) {
  const el = document.createElement("div");
  el.className = "item-meta-line";

  const segments = [];
  if (year) segments.push(String(year));
  if (sizeBytes > 0) {
    segments.push(formatBytes(sizeBytes));
  } else if (emptyLabel) {
    segments.push(emptyLabel);
  }
  if (qualityTag) segments.push(String(qualityTag));
  if (mediaType === "tv") segments.push("TV");

  const textSpan = document.createElement("span");
  textSpan.className = "item-meta-text";
  textSpan.textContent = segments.join(" · ");
  el.appendChild(textSpan);

  if (watched) {
    if (segments.length) {
      const sep = document.createElement("span");
      sep.className = "meta-sep";
      sep.setAttribute("aria-hidden", "true");
      sep.textContent = " · ";
      el.appendChild(sep);
    }
    const watchedEl = document.createElement("span");
    watchedEl.className = "meta-watched";
    if (watchedTitle) watchedEl.title = watchedTitle;
    const dot = document.createElement("span");
    dot.className = "meta-watched-dot";
    dot.setAttribute("aria-hidden", "true");
    watchedEl.appendChild(dot);
    watchedEl.appendChild(document.createTextNode("Watched"));
    el.appendChild(watchedEl);
  }

  return el;
}

let activeOverflowState = null;

export function closeOverflowMenu() {
  if (!activeOverflowState) return;
  const { pop, triggerBtn, cleanup } = activeOverflowState;
  activeOverflowState = null;
  if (cleanup) cleanup();
  if (triggerBtn) triggerBtn.setAttribute("aria-expanded", "false");
  if (pop) pop.remove();
}

function positionOverflowMenu(pop, anchorEl) {
  const rect = anchorEl.getBoundingClientRect();
  const popRect = pop.getBoundingClientRect();
  const margin = 8;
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

export function createOverflowMenu(entries, labelText = "") {
  const triggerBtn = document.createElement("button");
  triggerBtn.type = "button";
  triggerBtn.className = "btn btn-secondary btn-sm btn-overflow";
  triggerBtn.setAttribute("aria-haspopup", "menu");
  triggerBtn.setAttribute("aria-expanded", "false");
  triggerBtn.setAttribute("aria-label", labelText ? `More actions for ${labelText}` : "More actions");
  triggerBtn.title = "More actions";
  triggerBtn.innerHTML = `
    <svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
      <circle cx="5" cy="12" r="2"></circle>
      <circle cx="12" cy="12" r="2"></circle>
      <circle cx="19" cy="12" r="2"></circle>
    </svg>
  `;

  triggerBtn.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();

    const wasOpen = activeOverflowState && activeOverflowState.triggerBtn === triggerBtn;
    closeOverflowMenu();
    if (wasOpen) return;

    const pop = document.createElement("div");
    pop.className = "overflow-popover";
    pop.setAttribute("role", "menu");

    for (const entry of entries) {
      if (!entry) continue;
      if (entry.type === "divider") {
        const div = document.createElement("div");
        div.className = "overflow-divider";
        div.setAttribute("role", "separator");
        pop.appendChild(div);
        continue;
      }

      let menuItem;
      if (entry.href) {
        menuItem = document.createElement("a");
        menuItem.href = entry.href;
        menuItem.target = "_blank";
        menuItem.rel = "noopener noreferrer";
      } else {
        menuItem = document.createElement("button");
        menuItem.type = "button";
      }
      menuItem.className = `overflow-menu-item${entry.danger ? " danger" : ""}`;
      menuItem.setAttribute("role", "menuitem");
      menuItem.textContent = entry.label;
      if (entry.title) menuItem.title = entry.title;

      menuItem.addEventListener("click", (ev) => {
        if (!entry.href) {
          ev.preventDefault();
          ev.stopPropagation();
        }
        closeOverflowMenu();
        if (entry.onClick) {
          entry.onClick(ev, triggerBtn);
        }
      });

      pop.appendChild(menuItem);
    }

    document.body.appendChild(pop);
    triggerBtn.setAttribute("aria-expanded", "true");
    positionOverflowMenu(pop, triggerBtn);

    const onDocClick = (ev) => {
      if (!pop.contains(ev.target) && !triggerBtn.contains(ev.target)) {
        closeOverflowMenu();
      }
    };
    const onKeyDown = (ev) => {
      if (ev.key === "Escape") {
        closeOverflowMenu();
        triggerBtn.focus();
      }
    };
    const onResize = () => closeOverflowMenu();

    document.addEventListener("click", onDocClick);
    document.addEventListener("keydown", onKeyDown);
    window.addEventListener("resize", onResize);

    activeOverflowState = {
      pop,
      triggerBtn,
      cleanup: () => {
        document.removeEventListener("click", onDocClick);
        document.removeEventListener("keydown", onKeyDown);
        window.removeEventListener("resize", onResize);
      },
    };
  });

  return triggerBtn;
}

export function setEmptyState(container, message) {
  const el = document.createElement("div");
  el.className = "empty-state";
  el.textContent = message;
  container.replaceChildren(el);
}

export function hashCardId(prefix, key) {
  let hash = 0;
  for (let i = 0; i < key.length; i += 1) {
    hash = ((hash << 5) - hash + key.charCodeAt(i)) | 0;
  }
  return `${prefix}-${Math.abs(hash).toString(36)}`;
}

export function catalogCardId(remotePath) {
  return hashCardId("catalog-card", remotePath);
}

export function localCardId(localPath) {
  return hashCardId("local-card", localPath);
}

export function createProgressBox(progress, isVisible) {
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

export function sortTitleKey(item) {
  return String(item.metadata_title || item.display_title || item.title || item.folder_name || "").toLowerCase();
}

export function rotationExpiryRank(item) {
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

export function sortItems(items, sortMode) {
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

export function createCardCheckbox(key, card, labelText) {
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
    ui.updateBulkBar();
  });

  wrap.appendChild(cb);
  return wrap;
}

let scrollNavRaf = 0;

export function updateScrollNav() {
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

export function scheduleScrollNavUpdate() {
  if (scrollNavRaf) return;
  scrollNavRaf = window.requestAnimationFrame(updateScrollNav);
}
