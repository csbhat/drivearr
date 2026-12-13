import { api } from "./api.js";
import { $, formatLocalTimestamp, makeBadge, scheduleScrollNavUpdate, toast } from "./dom.js";
import { state } from "./state.js";

export function openActivityDrawer() {
  const backdrop = $("#activity-drawer-backdrop");
  const trigger = $("#activity-drawer-btn");
  if (!backdrop) return;
  backdrop.classList.remove("hidden");
  if (trigger) trigger.setAttribute("aria-expanded", "true");
  loadActivity();
}

export function closeActivityDrawer() {
  const backdrop = $("#activity-drawer-backdrop");
  const trigger = $("#activity-drawer-btn");
  if (!backdrop) return;
  backdrop.classList.add("hidden");
  if (trigger) trigger.setAttribute("aria-expanded", "false");
}

export function renderActivity() {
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

export async function loadActivity() {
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
