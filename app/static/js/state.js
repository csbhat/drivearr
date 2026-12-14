export function loadSavedPref(storageKey, allowed, fallback) {
  try {
    const val = window.localStorage.getItem(storageKey);
    if (val && allowed.includes(val)) return val;
  } catch (_) {
    // Ignore restricted storage environments.
  }
  return fallback;
}

export function savePref(storageKey, value) {
  try {
    window.localStorage.setItem(storageKey, value);
  } catch (_) {
    // Ignore restricted storage environments.
  }
}

export const loadSavedSort = loadSavedPref;
export const saveSort = savePref;

export const SORT_STORAGE_KEYS = {
  catalog: "drivearr_sort_catalog",
  local: "drivearr_sort_local",
};

export const VIEW_STORAGE_KEYS = {
  catalogMode: "drivearr_view_catalog",
  localMode: "drivearr_view_local",
  catalogThumbs: "drivearr_thumbs_catalog",
  localThumbs: "drivearr_thumbs_local",
};

export const THEME_STORAGE_KEY = "drivearr_theme";

export const state = {
  activeTab: "local",
  rcloneRemote: "",
  remoteProvider: "Cloud",
  remoteProviderShort: "Cloud",
  rcloneConfigured: false,
  jellyfinPublicUrl: "",
  jellyfinServerId: "",
  catalogType: "all",
  catalogStatus: "all",
  catalogQuery: "",
  catalogSort: loadSavedPref(SORT_STORAGE_KEYS.catalog, ["title_asc", "size_desc", "size_asc"], "title_asc"),
  catalogViewMode: loadSavedPref(VIEW_STORAGE_KEYS.catalogMode, ["list", "grid"], "list"),
  catalogShowThumbs: loadSavedPref(VIEW_STORAGE_KEYS.catalogThumbs, ["on", "off"], "on") !== "off",
  localType: "all",
  localStatus: "all",
  localQuery: "",
  localSort: loadSavedPref(SORT_STORAGE_KEYS.local, ["title_asc", "expiry_asc", "size_desc", "size_asc"], "title_asc"),
  localViewMode: loadSavedPref(VIEW_STORAGE_KEYS.localMode, ["list", "grid"], "list"),
  localShowThumbs: loadSavedPref(VIEW_STORAGE_KEYS.localThumbs, ["on", "off"], "on") !== "off",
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
  exportAllowMismatch: false,
  removeTargetId: null,
  removeMode: "remove",
  pollTimer: null,
  pollInFlight: false,
  trackedJobIds: [],
  trackedJobStatuses: {},
  trackedExportIds: [],
  trackedExportStatuses: {},
};

// Cross-module action registry wired in app.js to keep module imports acyclic.
export const ui = {};
