export function loadSavedSort(storageKey, allowed, fallback) {
  try {
    const val = window.localStorage.getItem(storageKey);
    if (val && allowed.includes(val)) return val;
  } catch (_) {
    // Ignore restricted storage environments.
  }
  return fallback;
}

export function saveSort(storageKey, value) {
  try {
    window.localStorage.setItem(storageKey, value);
  } catch (_) {
    // Ignore restricted storage environments.
  }
}

export const SORT_STORAGE_KEYS = {
  catalog: "drivearr_sort_catalog",
  local: "drivearr_sort_local",
};

export const state = {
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

// Cross-module action registry wired in app.js to keep module imports acyclic.
export const ui = {};
