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

export const CATALOG_SORT_OPTIONS = ["title_asc", "size_desc", "size_asc"];
export const LOCAL_SORT_OPTIONS = ["title_asc", "expiry_asc", "size_desc", "size_asc"];
export const VIEW_MODE_OPTIONS = ["list", "grid"];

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

export function getRemotePrefSuffix(remote = "") {
  const raw = String(remote || "").trim().toLowerCase();
  if (!raw) return "";
  const colonIdx = raw.indexOf(":");
  const name = colonIdx > 0 ? raw.slice(0, colonIdx) : raw;
  return name.replace(/[^a-z0-9_-]+/g, "_").replace(/^_+|_+$/g, "");
}

export function getCatalogStorageKey(baseKey, remote = "") {
  const suffix = getRemotePrefSuffix(remote);
  return suffix ? `${baseKey}:${suffix}` : baseKey;
}

export function loadCatalogPref(baseKey, allowed, fallback, remote = "") {
  const scopedKey = getCatalogStorageKey(baseKey, remote);
  if (scopedKey !== baseKey) {
    const scopedVal = loadSavedPref(scopedKey, allowed, null);
    if (scopedVal !== null) return scopedVal;
  }
  return loadSavedPref(baseKey, allowed, fallback);
}

export function saveCatalogPref(baseKey, value, remote = "") {
  const scopedKey = getCatalogStorageKey(baseKey, remote);
  savePref(scopedKey, value);
}

export const state = {
  activeTab: "local",
  rcloneRemote: "",
  remoteProvider: "Cloud",
  remoteProviderShort: "Cloud",
  rcloneConfigured: false,
  jellyfinPublicUrl: "",
  jellyfinLanUrl: "",
  jellyfinServerId: "",
  jellyfinConnected: false,
  catalogType: "all",
  catalogStatus: "all",
  catalogQuery: "",
  catalogSort: loadSavedPref(SORT_STORAGE_KEYS.catalog, CATALOG_SORT_OPTIONS, "title_asc"),
  catalogViewMode: loadSavedPref(VIEW_STORAGE_KEYS.catalogMode, VIEW_MODE_OPTIONS, "grid"),
  catalogShowThumbs: loadSavedPref(VIEW_STORAGE_KEYS.catalogThumbs, ["on", "off"], "on") !== "off",
  localType: "all",
  localStatus: "all",
  localQuery: "",
  localSort: loadSavedPref(SORT_STORAGE_KEYS.local, LOCAL_SORT_OPTIONS, "title_asc"),
  localViewMode: loadSavedPref(VIEW_STORAGE_KEYS.localMode, VIEW_MODE_OPTIONS, "grid"),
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
