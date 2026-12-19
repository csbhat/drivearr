import { api } from "./api.js";
import {
  $,
  catalogCardId,
  formatBytes,
  formatCountdown,
  formatDate,
  localCardId,
  makeButton,
  remoteProviderName,
  remoteProviderShortName,
  toast,
} from "./dom.js";
import { state, ui } from "./state.js";

const SIMILAR_MATCH_HINT = "Matched by title/year — not yet linked in Drivearr.";

function syncSimilarMatchHint(container, show, insertAfterEl = null) {
  if (!container) return;
  let hint = Array.from(container.children).find((el) => el.classList.contains("export-similar-hint")) || null;
  if (!show) {
    if (hint) hint.classList.add("hidden");
    return;
  }
  if (!hint) {
    hint = document.createElement("p");
    hint.className = "export-similar-hint";
    hint.textContent = SIMILAR_MATCH_HINT;
    if (insertAfterEl && insertAfterEl.parentNode === container) {
      insertAfterEl.insertAdjacentElement("afterend", hint);
    } else {
      container.appendChild(hint);
    }
  }
  hint.textContent = SIMILAR_MATCH_HINT;
  hint.classList.remove("hidden");
}

export function openTtlModal(target) {
  state.ttlTarget = target;
  state.ttlMode = "30";
  const isAdopt = target.mode === "adopt";
  const providerFull = remoteProviderName();
  const providerShort = remoteProviderShortName();
  $("#ttl-modal-title").textContent = isAdopt
    ? "Add Existing Local Folder to Rotation"
    : `Import Title from ${providerFull}`;
  $("#ttl-confirm-btn").textContent = isAdopt ? "Add to Rotation" : "Start Import";
  $("#ttl-subject").textContent = target.item.display_title;
  const sizeHint = target.item.size_bytes > 0 ? ` (${formatBytes(target.item.size_bytes)})` : "";
  const subpathEl = $("#ttl-subpath");
  subpathEl.textContent = isAdopt
    ? `Local: ${target.localFolderName} ↔ ${providerShort}: ${target.item.remote_path}${sizeHint}`
    : `${target.item.remote_path}${sizeHint}`;
  syncSimilarMatchHint(
    subpathEl.parentNode,
    isAdopt && target.item.local_status === "unmanaged_similar",
    subpathEl
  );

  const defaultDate = new Date(Date.now() + 30 * 86400 * 1000).toISOString().slice(0, 10);
  $("#custom-date-input").value = defaultDate;
  $("#custom-date-input").min = new Date().toISOString().slice(0, 10);

  document.querySelectorAll(".preset-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === "30");
  });
  $("#custom-date-row").classList.add("hidden");
  $("#ttl-modal").classList.remove("hidden");
}

export function closeTtlModal() {
  $("#ttl-modal").classList.add("hidden");
  state.ttlTarget = null;
}

export async function confirmTtlModal() {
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
      await Promise.all([ui.loadRotations(), ui.loadCatalog(false), ui.loadHealth()]);
    } else {
      const res = await api("/api/rotations/import", { method: "POST", body: JSON.stringify(payload) });
      const created = res.item;
      toast(`Started importing "${item.display_title}"`);
      closeTtlModal();

      if (created) {
        item.local_status = "managed";
        item.rotation = created;
        const catCard = document.getElementById(catalogCardId(item.remote_path));
        if (catCard) {
          catCard.dataset.catalogRotationId = String(created.id);
          const catActions = catCard.querySelector('[data-role="catalog-actions"]');
          if (catActions) {
            catActions.replaceChildren(
              makeButton("Manage", "btn-secondary btn-sm", () => ui.switchTab("local")),
              makeButton("Cancel", "btn-danger btn-sm", () => ui.cancelJob("rotation", created.id))
            );
          }
          ui.patchJobDom(created);
        }
      }
      await Promise.all([ui.loadRotations(), ui.loadHealth()]);
    }
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
  }
}

export async function extendRotation(id, days) {
  try {
    await api(`/api/rotations/${id}/extend`, {
      method: "POST",
      body: JSON.stringify({ days }),
    });
    toast(`Extended expiration by +${days} days`);
    await Promise.all([ui.loadRotations(), ui.loadCatalog(false)]);
  } catch (err) {
    toast(err.message, "error");
  }
}

export async function togglePin(id, pinned) {
  try {
    await api(`/api/rotations/${id}/pin`, {
      method: "POST",
      body: JSON.stringify({ pinned }),
    });
    toast(pinned ? "Expiry paused (excluded from auto-deletion)" : "Expiry resumed");
    await Promise.all([ui.loadRotations(), ui.loadCatalog(false)]);
  } catch (err) {
    toast(err.message, "error");
  }
}

export function toDatetimeLocalValue(isoOrMs) {
  const dt = typeof isoOrMs === "number" ? new Date(isoOrMs) : new Date(isoOrMs);
  if (Number.isNaN(dt.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
}

export function openExpiryModal(item) {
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

export function closeExpiryModal() {
  $("#expiry-modal").classList.add("hidden");
  state.expiryTarget = null;
}

export async function quickExtendExpiryModal(days) {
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

export async function saveExpiryModal() {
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
    await Promise.all([ui.loadRotations(), ui.loadCatalog(false), ui.loadHealth()]);
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
  }
}

export function openBulkUnmanageModal(selected) {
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
    `No local files or ${remoteProviderName()} copies will be deleted. Selected titles stop auto-expiring and are removed from Jellyfin's Leaving Soon collection.`;
  confirmBtn.textContent = `Unmanage (${eligible.length})`;
  confirmBtn.className = "btn btn-primary";
  $("#remove-modal").classList.remove("hidden");
}

export function openRemoveModal(item, mode = "remove") {
  state.removeTargetId = item.id;
  state.removeMode = mode;
  const label = item.metadata_title || item.title;
  const confirmBtn = $("#remove-confirm-btn");

  const providerFull = remoteProviderName();
  if (mode === "unmanage") {
    $("#remove-modal-title").textContent = "Stop Rotating & Unmanage";
    $("#remove-modal-text").textContent = `Stop rotating "${label}" and keep local files on disk? (${item.local_path})`;
    $("#remove-modal-note").textContent =
      `Local files and the ${providerFull} remote copy remain completely untouched. The item stops auto-expiring and is removed from Jellyfin's Leaving Soon collection.`;
    confirmBtn.textContent = "Unmanage";
    confirmBtn.className = "btn btn-primary";
  } else {
    const remoteLabel = state.rcloneRemote || providerFull;
    $("#remove-modal-title").textContent = "Remove Local Copy";
    $("#remove-modal-text").textContent = `Delete "${label}" (${item.local_path}) from local disk now? (Remote copy on ${remoteLabel} remains intact)`;
    $("#remove-modal-note").innerHTML =
      "Safety check: <code>rclone lsjson</code> will verify matching files exist on the remote before deleting the local folder. Jellyfin will be refreshed immediately afterward.";
    confirmBtn.textContent = "Remove Now";
    confirmBtn.className = "btn btn-danger";
  }
  $("#remove-modal").classList.remove("hidden");
}

export function closeRemoveModal() {
  state.removeTargetId = null;
  state.removeMode = "remove";
  $("#remove-modal").classList.add("hidden");
}

export async function confirmRemove() {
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
      ui.clearSelection();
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
      toast(`Local folder verified on ${remoteProviderName()}, removed, and Jellyfin refreshed`);
    }
    await Promise.all([ui.loadRotations(), ui.loadCatalog(false), ui.loadLocalLibrary(false), ui.loadHealth()]);
  } catch (err) {
    toast(err.message, "error");
    await ui.loadRotations();
  } finally {
    btn.disabled = false;
  }
}

export function openBulkExportModal(selected) {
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
  state.exportReplaceMode = "separate";

  const providerFull = remoteProviderName();
  const providerShort = remoteProviderShortName();
  const totalBytes = eligible.reduce((sum, it) => sum + Number(it.size_bytes || 0), 0);
  const titleEl = $("#export-modal-title");
  if (titleEl) {
    titleEl.textContent = `Export ${eligible.length} Selected Item${eligible.length === 1 ? "" : "s"}`;
  }
  const subEl = $("#export-modal-subtitle");
  if (subEl) {
    subEl.textContent = `Export to ${providerFull} · ${formatBytes(totalBytes)}`;
    subEl.title = eligible.map((it) => it.folder_name).join(", ");
  }

  const warn = $("#export-drive-warning");
  const onDriveCount = eligible.filter((it) => it.drive_status && it.drive_status !== "local_only").length;
  if (onDriveCount > 0) {
    warn.textContent = `${onDriveCount} selected folder${onDriveCount === 1 ? "" : "s"} already match existing ${providerShort} folders; rclone copy will upload only missing or changed files.`;
    warn.classList.remove("hidden");
  } else {
    warn.classList.add("hidden");
  }
  const matchesBox = $("#export-matches-box");
  if (matchesBox) {
    matchesBox.classList.add("hidden");
    syncSimilarMatchHint(matchesBox, false);
    if (matchesBox.parentNode) syncSimilarMatchHint(matchesBox.parentNode, false);
  }
  const disclosure = $("#export-advanced-disclosure");
  if (disclosure) {
    disclosure.open = false;
    disclosure.classList.add("hidden");
  }

  document.querySelectorAll("#export-ttl-presets .ttl-chip").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === "30");
  });
  const defaultDate = new Date(Date.now() + 30 * 86400 * 1000).toISOString().slice(0, 10);
  $("#export-custom-date-input").value = defaultDate;
  $("#export-custom-date-input").min = new Date().toISOString().slice(0, 10);
  $("#export-custom-date-row").classList.add("hidden");
  updateExportModalModeUI();
  $("#export-modal").classList.remove("hidden");
}

export function extractExplicitResolution(qualityTag, folderName) {
  const hay = `${qualityTag || ""} ${folderName || ""}`;
  if (/(?<![a-z0-9])(2160p|4k)(?![a-z0-9])/i.test(hay)) return "2160p";
  if (/(?<![a-z0-9])1080p(?![a-z0-9])/i.test(hay)) return "1080p";
  if (/(?<![a-z0-9])720p(?![a-z0-9])/i.test(hay)) return "720p";
  if (/(?<![a-z0-9])480p(?![a-z0-9])/i.test(hay)) return "480p";
  return null;
}

export function shouldDefaultSeparateExport(localItem, matchedDriveItem) {
  if (!localItem || !matchedDriveItem) return false;
  const localRes = extractExplicitResolution(localItem.quality_tag, localItem.folder_name);
  const matchRes = extractExplicitResolution(matchedDriveItem.quality_tag, matchedDriveItem.folder_name);
  return Boolean(localRes && matchRes && localRes !== matchRes);
}

export function getSelectedExportMatchFolder(item) {
  const matches = Array.isArray(item?.drive_matches) ? item.drive_matches : [];
  if (!matches.length) return "";
  const replaceSelect = $("#export-replace-select");
  return (replaceSelect && replaceSelect.value) || matches[0].folder_name || "";
}

export function resolveMatchedRemotePath(item, folderName) {
  const base = String(item?.target_remote_path || "");
  if (!base || !folderName) return base;
  const idx = base.lastIndexOf("/");
  return idx >= 0 ? `${base.slice(0, idx + 1)}${folderName}` : base;
}

const RELEASE_SPEC_PATTERNS = [
  { re: /\b(?:blu-?ray|bdrip|brrip)\b/i, label: "BluRay" },
  { re: /\bremux\b/i, label: "Remux" },
  { re: /\bweb-?dl\b/i, label: "WEB-DL" },
  { re: /\bwebrip\b/i, label: "WEBRip" },
  { re: /\bhdtv\b/i, label: "HDTV" },
  { re: /\b(?:x265|h\.?265|hevc)\b/i, label: "x265" },
  { re: /\b(?:x264|h\.?264)\b/i, label: "x264" },
  { re: /\bav1\b/i, label: "AV1" },
  { re: /\b10bit\b/i, label: "10bit" },
];

export function formatComparisonSpecs(sizeBytes, qualityTag, folderName, count = 0, countWord = "files") {
  const bits = [formatBytes(sizeBytes || 0)];
  if (qualityTag) bits.push(String(qualityTag));
  const seenLower = new Set(bits.map((b) => b.toLowerCase()));
  const folder = String(folderName || "");
  for (const { re, label } of RELEASE_SPEC_PATTERNS) {
    if (re.test(folder) && !seenLower.has(label.toLowerCase())) {
      bits.push(label);
      seenLower.add(label.toLowerCase());
    }
  }
  if (count > 1) {
    bits.push(`${count} ${countWord}`);
  }
  return bits.join(" · ");
}

export function renderExportComparison(item) {
  const grid = $("#export-compare-grid");
  if (!grid) return;
  const matches = Array.isArray(item?.drive_matches) ? item.drive_matches : [];
  if (!matches.length) {
    grid.replaceChildren();
    grid.classList.add("hidden");
    return;
  }

  const selectedFolder = getSelectedExportMatchFolder(item);
  const remoteMatch = matches.find((m) => m.folder_name === selectedFolder) || matches[0];
  const providerShort = remoteProviderShortName();

  const buildCol = (heading, specsText, tooltipText) => {
    const col = document.createElement("div");
    col.className = "export-compare-col";
    if (tooltipText) col.title = tooltipText;

    const label = document.createElement("div");
    label.className = "export-compare-label";
    label.textContent = heading;

    const meta = document.createElement("div");
    meta.className = "export-compare-meta";
    meta.textContent = specsText;

    col.appendChild(label);
    col.appendChild(meta);
    return col;
  };

  const targetRemote = resolveMatchedRemotePath(item, remoteMatch.folder_name || item.folder_name);
  const localSpecs = formatComparisonSpecs(
    item.size_bytes,
    item.quality_tag,
    item.folder_name,
    Number(item.video_count || 0),
    "videos"
  );
  const remoteSpecs = formatComparisonSpecs(
    remoteMatch.size_bytes,
    remoteMatch.quality_tag,
    remoteMatch.folder_name,
    Number(remoteMatch.file_count || 0),
    "files"
  );

  grid.replaceChildren(
    buildCol("Local", localSpecs, `${item.folder_name}\n${item.local_path || ""}`),
    buildCol(`Remote (${providerShort})`, remoteSpecs, `${remoteMatch.folder_name}\n${targetRemote || ""}`)
  );
  grid.classList.remove("hidden");
}

export function hideExportVideoMismatch() {
  state.exportAllowMismatch = false;
  const box = $("#export-mismatch-box");
  const grid = $("#export-mismatch-grid");
  if (box) box.classList.add("hidden");
  if (grid) grid.replaceChildren();
}

export function showExportVideoMismatch(data) {
  state.exportAllowMismatch = true;
  const box = $("#export-mismatch-box");
  const grid = $("#export-mismatch-grid");
  if (!box || !grid) return;

  const providerShort = remoteProviderShortName();
  const buildVideoCol = (heading, videos) => {
    const col = document.createElement("div");
    col.className = "export-compare-col";

    const label = document.createElement("div");
    label.className = "export-compare-label";
    label.textContent = heading;
    col.appendChild(label);

    const list = document.createElement("ul");
    list.className = "export-mismatch-list";
    const entries = Array.isArray(videos) ? videos : [];
    if (!entries.length) {
      const li = document.createElement("li");
      li.textContent = "No video files";
      list.appendChild(li);
    } else {
      for (const v of entries) {
        const li = document.createElement("li");
        const nameEl = document.createElement("span");
        nameEl.className = "export-mismatch-name";
        nameEl.textContent = v.name || "Unknown";
        nameEl.title = v.name || "";
        const sizeEl = document.createElement("span");
        sizeEl.className = "export-mismatch-size";
        sizeEl.textContent = formatBytes(v.size_bytes || 0);
        li.appendChild(nameEl);
        li.appendChild(sizeEl);
        list.appendChild(li);
      }
    }
    col.appendChild(list);
    return col;
  };

  grid.replaceChildren(
    buildVideoCol("Local Videos", data?.local_videos),
    buildVideoCol(`Remote (${providerShort}) Videos`, data?.remote_videos)
  );
  box.classList.remove("hidden");

  const confirmBtn = $("#export-confirm-btn");
  if (confirmBtn) {
    confirmBtn.textContent = "Keep Remote Copy & Delete Local";
    confirmBtn.className = "btn btn-danger";
  }
}

export function updateExportModalModeUI() {
  hideExportVideoMismatch();
  const item = state.exportTarget;
  const isSingle = Boolean(item && !item.bulk);
  const matches = isSingle && Array.isArray(item.drive_matches) ? item.drive_matches : [];
  const hasMatches = matches.length > 0;
  const mode = hasMatches ? state.exportReplaceMode : "separate";
  const isLink = hasMatches && mode === "link";
  const providerFull = remoteProviderName();

  const replaceSelect = $("#export-replace-select");
  if (replaceSelect) {
    replaceSelect.disabled = mode === "separate";
  }

  if (isSingle) {
    renderExportComparison(item);
    const selectedFolder = getSelectedExportMatchFolder(item);
    const remoteMatch = matches.find((m) => m.folder_name === selectedFolder) || matches[0] || null;
    const isSimilar =
      item.drive_status === "on_drive_similar" || Boolean(remoteMatch && remoteMatch.match_type === "similar");
    const matchesBox = $("#export-matches-box");
    const compareGrid = $("#export-compare-grid");
    const modalBody = matchesBox ? matchesBox.parentNode : null;
    if (hasMatches && matchesBox) {
      if (modalBody) syncSimilarMatchHint(modalBody, false);
      syncSimilarMatchHint(matchesBox, isSimilar, compareGrid);
    } else {
      if (matchesBox) syncSimilarMatchHint(matchesBox, false);
      syncSimilarMatchHint(modalBody, isSimilar, matchesBox);
    }
    const subEl = $("#export-modal-subtitle");
    if (subEl) {
      subEl.textContent = hasMatches ? `Backed up on ${providerFull}` : `Export to ${providerFull}`;
      const targetFolder = getSelectedExportMatchFolder(item) || item.folder_name;
      const targetRemote = resolveMatchedRemotePath(item, targetFolder);
      subEl.title = isLink
        ? `${item.local_path} ↔ ${targetRemote}`
        : `${item.local_path} → ${item.target_remote_path}`;
    }
  }

  const linkSection = $("#export-link-section");
  const uploadSection = $("#export-upload-section");
  const disclosure = $("#export-advanced-disclosure");

  if (linkSection) linkSection.classList.toggle("hidden", !isLink);
  if (uploadSection) uploadSection.classList.toggle("hidden", isLink);
  if (disclosure) disclosure.classList.toggle("hidden", !hasMatches);

  if (isLink && state.exportPostAction === "keep_local") {
    state.exportPostAction = "keep_rotation";
  }

  document.querySelectorAll("#export-link-segmented .segmented-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.action === state.exportPostAction);
  });
  document.querySelectorAll("#export-post-options .segmented-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.action === state.exportPostAction);
  });

  const removeHint = $("#export-remove-hint");
  if (removeHint) {
    removeHint.classList.toggle("hidden", !(isLink && state.exportPostAction === "delete_local"));
  }

  $("#export-ttl-section").classList.toggle("hidden", state.exportPostAction !== "keep_rotation");
  $("#export-custom-date-row").classList.toggle(
    "hidden",
    state.exportPostAction !== "keep_rotation" || state.exportTtlMode !== "custom"
  );

  const postLabel = $("#export-post-action-label");
  if (postLabel) {
    postLabel.textContent = "After verified upload:";
  }

  const confirmBtn = $("#export-confirm-btn");
  if (confirmBtn) {
    if (isLink) {
      if (state.exportPostAction === "delete_local") {
        confirmBtn.textContent = "Verify & Remove Local";
        confirmBtn.className = "btn btn-danger";
      } else {
        confirmBtn.textContent = "Add to Rotation";
        confirmBtn.className = "btn btn-primary";
      }
    } else if (mode === "replace") {
      confirmBtn.textContent = "Replace & Upload";
      confirmBtn.className = "btn btn-primary";
    } else {
      confirmBtn.textContent = "Start Export";
      confirmBtn.className = "btn btn-primary";
    }
  }
}

export function openExportModal(item, options = {}) {
  state.exportTarget = item;
  state.exportTtlMode = "30";

  const providerFull = remoteProviderName();
  const titleEl = $("#export-modal-title");
  if (titleEl) {
    const yr = item.production_year ? ` (${item.production_year})` : "";
    titleEl.textContent = `${item.display_title}${yr}`;
  }

  const replaceLabel = $("#export-mode-replace-label");
  if (replaceLabel) replaceLabel.textContent = `Replace existing ${providerFull} folder`;

  const matches = Array.isArray(item.drive_matches) ? item.drive_matches : [];
  const matchesBox = $("#export-matches-box");
  const replaceSelect = $("#export-replace-select");
  const sepRadio = $("#export-mode-separate");
  const repRadio = $("#export-mode-replace");
  const disclosure = $("#export-advanced-disclosure");

  if (matches.length > 0 && matchesBox && replaceSelect && sepRadio && repRadio) {
    replaceSelect.innerHTML = "";
    for (const m of matches) {
      const opt = document.createElement("option");
      opt.value = m.folder_name;
      opt.textContent = m.quality_tag ? `${m.folder_name} (${m.quality_tag})` : m.folder_name;
      replaceSelect.appendChild(opt);
    }

    $("#export-mode-separate-label").textContent = `Upload as separate folder (${item.folder_name})`;
    const initialMode =
      options && ["link", "replace", "separate"].includes(options.initialMode)
        ? options.initialMode
        : "link";
    state.exportReplaceMode = initialMode;
    state.exportPostAction = initialMode === "link" ? "keep_rotation" : "keep_local";

    sepRadio.checked = state.exportReplaceMode === "separate";
    repRadio.checked = state.exportReplaceMode === "replace";
    if (disclosure) {
      disclosure.open = initialMode !== "link";
    }
    replaceSelect.classList.toggle("hidden", matches.length <= 1);
    matchesBox.classList.remove("hidden");
  } else if (matchesBox) {
    state.exportReplaceMode = "separate";
    state.exportPostAction = "keep_local";
    if (disclosure) disclosure.open = false;
    matchesBox.classList.add("hidden");
  }

  const warn = $("#export-drive-warning");
  const notes = [];
  if (!matches.length) {
    if (item.drive_status === "on_drive_exact") {
      notes.push(`Already exists on ${providerFull} (${item.matched_drive_folders[0]}). rclone copy will upload only missing or changed files.`);
    } else if (item.drive_status === "on_drive_similar") {
      notes.push(`Similar ${providerFull} folder found: ${item.matched_drive_folders.join(", ")}. Exporting will upload to ${item.target_remote_path}.`);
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

  document.querySelectorAll("#export-ttl-presets .ttl-chip").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === "30");
  });
  const defaultDate = new Date(Date.now() + 30 * 86400 * 1000).toISOString().slice(0, 10);
  $("#export-custom-date-input").value = defaultDate;
  $("#export-custom-date-input").min = new Date().toISOString().slice(0, 10);
  $("#export-custom-date-row").classList.add("hidden");
  updateExportModalModeUI();
  $("#export-modal").classList.remove("hidden");
}

export function closeExportModal() {
  hideExportVideoMismatch();
  $("#export-modal").classList.add("hidden");
  state.exportTarget = null;
}

export async function confirmExportModal() {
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
      ui.clearSelection();
      if (queued > 0) {
        toast(`Queued ${queued} export${queued === 1 ? "" : "s"} to ${remoteProviderName()}`);
      }
      if (errors.length) {
        toast(errors[0], "error");
      }
      await Promise.all([ui.loadLocalLibrary(false), ui.loadRotations(), ui.loadHealth()]);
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
          if (state.exportPostAction === "delete_local" && state.exportAllowMismatch) {
            singlePayload.allow_remote_video_mismatch = true;
          }
        }
      }
      const res = await api("/api/exports", {
        method: "POST",
        body: JSON.stringify(singlePayload),
      });
      const created = res.item;
      const isLinked = singlePayload.conflict_mode === "link" || (created && created.status === "completed");
      const providerFull = remoteProviderName();
      toast(
        isLinked
          ? `Linked "${item.display_title}" to existing ${providerFull} copy`
          : `Started exporting "${item.display_title}" to ${providerFull}`
      );
      closeExportModal();

      if (isLinked) {
        await Promise.all([ui.loadLocalLibrary(false), ui.loadRotations(), ui.loadHealth()]);
      } else {
        if (created) {
          item.export_job = created;
          const card = document.getElementById(localCardId(item.local_path));
          if (card) {
            card.dataset.exportId = String(created.id);
            ui.patchExportDom(created);
          }
        }
        ui.syncPolling();
        await ui.loadHealth();
      }
    }
  } catch (err) {
    if (err && err.status === 409 && err.data && err.data.code === "remote_video_mismatch") {
      showExportVideoMismatch(err.data);
      toast("Remote video differs from local — confirm below to keep remote & delete local", "error");
    } else {
      toast(err.message, "error");
    }
  } finally {
    btn.disabled = false;
  }
}
