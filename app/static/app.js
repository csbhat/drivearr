import { closeActivityDrawer, loadActivity, openActivityDrawer, renderActivity } from "./js/activity.js";
import { api } from "./js/api.js";
import { $, copyTextToClipboard, remoteProviderName, scheduleScrollNavUpdate, toast } from "./js/dom.js";
import { loadCatalog, refreshItemMetadata, renderCatalog } from "./js/drive_tab.js";
import {
  cancelJob,
  clearSelection,
  loadLocalLibrary,
  loadRotations,
  patchExportDom,
  patchJobDom,
  renderLocalLibrary,
  selectAllVisible,
  switchTab,
  syncPolling,
  updateBulkBar,
  updateLocalSummaryBar,
} from "./js/local_tab.js";
import {
  closeExpiryModal,
  closeExportModal,
  closeRemoveModal,
  closeTtlModal,
  confirmExportModal,
  confirmRemove,
  confirmTtlModal,
  openBulkExportModal,
  openBulkUnmanageModal,
  openExpiryModal,
  openExportModal,
  openRemoveModal,
  openTtlModal,
  quickExtendExpiryModal,
  saveExpiryModal,
  toDatetimeLocalValue,
  togglePin,
  updateExportModalModeUI,
} from "./js/modals.js";
import {
  loadAuthStatus,
  loadBwLimit,
  loadHealth,
  openSettingsModal,
  recordRemoteSubpath,
  saveSettings,
  switchSettingsTab,
  syncRcloneOnboardingHints,
  syncRemoteChipsActive,
  testJellyfinFromSettings,
  testNotificationFromSettings,
  testRcloneFromSettings,
} from "./js/settings.js";
import { SORT_STORAGE_KEYS, THEME_STORAGE_KEY, VIEW_STORAGE_KEYS, loadSavedPref, savePref, saveSort, state, ui } from "./js/state.js";

Object.assign(ui, {
  cancelJob,
  clearSelection,
  loadActivity,
  loadCatalog,
  loadHealth,
  loadLocalLibrary,
  loadRotations,
  openBulkExportModal,
  openBulkUnmanageModal,
  openExpiryModal,
  openExportModal,
  openRemoveModal,
  openTtlModal,
  patchExportDom,
  patchJobDom,
  refreshItemMetadata,
  renderLocalLibrary,
  switchTab,
  syncPolling,
  togglePin,
  updateBulkBar,
  updateLocalSummaryBar,
});

function initThemeToggle() {
  const btn = $("#theme-toggle-btn");
  const syncThemeUi = (theme) => {
    const resolved = theme === "light" ? "light" : "dark";
    document.documentElement.dataset.theme = resolved;
    if (btn) {
      const label = resolved === "light" ? "Switch to dark mode" : "Switch to light mode";
      btn.title = label;
      btn.setAttribute("aria-label", label);
    }
  };

  const initial =
    document.documentElement.dataset.theme === "light" ||
    loadSavedPref(THEME_STORAGE_KEY, ["dark", "light"], "dark") === "light"
      ? "light"
      : "dark";
  syncThemeUi(initial);

  if (btn) {
    btn.addEventListener("click", () => {
      const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
      savePref(THEME_STORAGE_KEY, next);
      syncThemeUi(next);
    });
  }
}

function initEvents() {
  initThemeToggle();
  document.querySelectorAll(".tab").forEach((el) => {
    el.addEventListener("click", () => switchTab(el.dataset.tab));
  });

  $("#catalog-type-filter").addEventListener("change", (e) => {
    const val = e.target.value;
    state.catalogType = val === "movies" ? "movie" : val;
    loadCatalog(false);
  });

  const catalogStatusEl = $("#catalog-status-filter");
  if (catalogStatusEl) {
    catalogStatusEl.value = state.catalogStatus;
    catalogStatusEl.addEventListener("change", (e) => {
      state.catalogStatus = e.target.value;
      renderCatalog();
    });
  }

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

  const wireViewControls = (
    toggleSel,
    thumbsSel,
    modeKey,
    thumbsKey,
    getMode,
    setMode,
    getThumbs,
    setThumbs,
    onRender
  ) => {
    const toggleEl = $(toggleSel);
    const thumbsBtn = $(thumbsSel);
    const syncThumbsVisibility = () => {
      if (!thumbsBtn) return;
      thumbsBtn.classList.toggle("hidden", getMode() === "grid");
    };

    if (toggleEl) {
      const syncBtns = () => {
        const cur = getMode();
        toggleEl.querySelectorAll("[data-view]").forEach((btn) => {
          const isActive = btn.dataset.view === cur;
          btn.classList.toggle("active", isActive);
          btn.setAttribute("aria-pressed", isActive ? "true" : "false");
        });
        syncThumbsVisibility();
      };
      syncBtns();
      toggleEl.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-view]");
        if (!btn) return;
        const nextMode = btn.dataset.view === "grid" ? "grid" : "list";
        if (nextMode === getMode()) return;
        setMode(nextMode);
        savePref(modeKey, nextMode);
        syncBtns();
        onRender();
      });
    }

    if (thumbsBtn) {
      const syncThumbs = () => {
        const enabled = Boolean(getThumbs());
        thumbsBtn.classList.toggle("active", enabled);
        thumbsBtn.setAttribute("aria-pressed", enabled ? "true" : "false");
      };
      syncThumbs();
      syncThumbsVisibility();
      thumbsBtn.addEventListener("click", () => {
        const next = !getThumbs();
        setThumbs(next);
        savePref(thumbsKey, next ? "on" : "off");
        syncThumbs();
        onRender();
      });
    }
  };

  wireViewControls(
    "#local-view-toggle",
    "#local-thumbs-toggle",
    VIEW_STORAGE_KEYS.localMode,
    VIEW_STORAGE_KEYS.localThumbs,
    () => state.localViewMode,
    (v) => { state.localViewMode = v; },
    () => state.localShowThumbs,
    (v) => { state.localShowThumbs = v; },
    renderLocalLibrary
  );
  wireViewControls(
    "#catalog-view-toggle",
    "#catalog-thumbs-toggle",
    VIEW_STORAGE_KEYS.catalogMode,
    VIEW_STORAGE_KEYS.catalogThumbs,
    () => state.catalogViewMode,
    (v) => { state.catalogViewMode = v; },
    () => state.catalogShowThumbs,
    (v) => { state.catalogShowThumbs = v; },
    renderCatalog
  );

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
      toast(`Refreshing ${remoteProviderName()} catalog...`);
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

  const localStatusEl = $("#local-status-filter");
  if (localStatusEl) {
    localStatusEl.value = state.localStatus;
    localStatusEl.addEventListener("change", (e) => {
      state.localStatus = e.target.value;
      renderLocalLibrary();
    });
  }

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
      toast(`Refreshing local library & ${remoteProviderName()} status...`);
    }
    await loadLocalLibrary(true);
  });

  const wireSegmentedExportActions = (sel) => {
    const el = $(sel);
    if (!el) return;
    el.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-action]");
      if (!btn) return;
      state.exportPostAction = btn.dataset.action;
      updateExportModalModeUI();
    });
  };
  wireSegmentedExportActions("#export-link-segmented");
  wireSegmentedExportActions("#export-post-options");

  $("#export-ttl-presets").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-mode]");
    if (!btn) return;
    state.exportTtlMode = btn.dataset.mode;
    document.querySelectorAll("#export-ttl-presets .ttl-chip").forEach((b) =>
      b.classList.toggle("active", b === btn)
    );
    $("#export-custom-date-row").classList.toggle("hidden", state.exportTtlMode !== "custom");
  });

  const exportDisclosure = $("#export-advanced-disclosure");
  if (exportDisclosure) {
    exportDisclosure.addEventListener("toggle", () => {
      if (!state.exportTarget || state.exportTarget.bulk) return;
      if (exportDisclosure.open === (state.exportReplaceMode !== "link")) return;
      if (exportDisclosure.open) {
        state.exportReplaceMode = "replace";
        const repRadio = $("#export-mode-replace");
        if (repRadio) repRadio.checked = true;
        if (state.exportPostAction === "delete_local" || state.exportPostAction === "keep_rotation") {
          state.exportPostAction = "keep_local";
        }
      } else {
        state.exportReplaceMode = "link";
        state.exportPostAction = "keep_rotation";
      }
      updateExportModalModeUI();
    });
  }

  $("#export-modal-close").addEventListener("click", closeExportModal);
  $("#export-cancel-btn").addEventListener("click", closeExportModal);
  $("#export-confirm-btn").addEventListener("click", confirmExportModal);
  ["export-mode-separate", "export-mode-replace"].forEach((id) => {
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
  const bannerDismissBtn = $("#banner-dismiss-btn");
  if (bannerDismissBtn) {
    bannerDismissBtn.addEventListener("click", () => {
      try {
        sessionStorage.setItem("drivearr_jf_banner_dismissed", "1");
      } catch (_) {
        // Ignore restricted storage environments.
      }
      const warning = $("#jellyfin-warning");
      if (warning) warning.classList.add("hidden");
    });
  }
  document.querySelectorAll(".settings-tab").forEach((el) => {
    el.addEventListener("click", () => switchSettingsTab(el.dataset.settingsTab));
  });
  const testRcloneBtn = $("#settings-test-rclone-btn");
  if (testRcloneBtn) testRcloneBtn.addEventListener("click", testRcloneFromSettings);
  const copyRcloneCmdBtn = $("#settings-copy-rclone-cmd-btn");
  if (copyRcloneCmdBtn) {
    copyRcloneCmdBtn.addEventListener("click", async () => {
      const cmdText = ($("#settings-rclone-cmd")?.textContent || "").trim();
      if (!cmdText) return;
      const ok = await copyTextToClipboard(cmdText);
      toast(ok ? "Copied rclone setup command" : "Clipboard copy failed", ok ? "ok" : "error");
    });
  }
  const rcloneInput = $("#settings-rclone-remote");
  if (rcloneInput) {
    rcloneInput.addEventListener("input", (e) => {
      recordRemoteSubpath(e.target.value);
      syncRemoteChipsActive(e.target.value);
      syncRcloneOnboardingHints(e.target.value);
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
