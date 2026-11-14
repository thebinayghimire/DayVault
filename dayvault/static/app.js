"use strict";

const $ = (id) => document.getElementById(id);

const state = {
  status: null,
  settings: null,
  options: null,
  eventSource: null,
  live: false,
  apiOnline: false,
  dirty: false,
  filter: "all",
  page: 1,
  limit: 25,
  search: "",
  sort: "newest",
  activity: [],
  statusTimer: null,
  toastTimer: null,
  refreshTimer: null,
  searchTimer: null,
  lastEventId: null,
};

const STATE_LABELS = {
  idle: "Idle",
  preparing: "Preparing",
  running: "Syncing",
  pausing: "Pausing",
  paused: "Paused",
  cancelling: "Cancelling",
  completed: "Complete",
  failed: "Error",
  cancelled: "Cancelled",
};

const ACTIVE_STATES = new Set(["preparing", "running", "pausing", "paused", "cancelling"]);

/* ------------------------------------------------------------------ */
/* Formatting                                                          */
/* ------------------------------------------------------------------ */
const fmtNumber = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  return Number(value).toLocaleString();
};

function fmtBytes(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  let size = Math.max(0, Number(value));
  const units = ["B", "KB", "MB", "GB", "TB"];
  for (let i = 0; i < units.length; i += 1) {
    if (size < 1024 || i === units.length - 1) {
      return i === 0 ? `${Math.round(size)} B` : `${size.toFixed(1)} ${units[i]}`;
    }
    size /= 1024;
  }
  return "—";
}

function fmtDuration(seconds) {
  if (seconds === null || seconds === undefined || Number.isNaN(Number(seconds))) return "—";
  let total = Math.max(0, Math.round(Number(seconds)));
  const h = Math.floor(total / 3600);
  total %= 3600;
  const m = Math.floor(total / 60);
  const s = total % 60;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${s}s`;
  return `${s}s`;
}

function fmtTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function fmtRelative(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  const diff = (date.getTime() - Date.now()) / 1000;
  const abs = Math.abs(diff);
  let text;
  if (abs < 45) text = diff >= 0 ? "in a moment" : "just now";
  else if (abs < 3600) text = `${Math.round(abs / 60)} min`;
  else if (abs < 86400) text = `${Math.round(abs / 3600)} hr`;
  else text = `${Math.round(abs / 86400)} day`;
  if (text === "just now" || text === "in a moment") return text;
  return diff >= 0 ? `in ${text}` : `${text} ago`;
}

function fmtClock(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

const stageLabel = (stage) => ({
  starting: "Preparing",
  downloading: "Downloading from iCloud",
  download_complete: "Download complete",
  converting: "Converting preview",
  uploading: "Uploading to Telegram",
  uploaded: "Delivered",
  verifying: "Verifying delivery",
  cleanup: "Cleaning transient files",
}[stage] || (stage ? String(stage).replace(/_/g, " ") : "Working"));

const statusLabel = (status) => ({
  uploaded: "Uploaded",
  verified: "Verified",
  verified_preview: "Preview verified",
  pending: "Pending",
  failed: "Failed",
  interrupted: "Interrupted",
  skipped: "Skipped",
  completed: "Completed",
  completed_with_errors: "Completed with errors",
  cancelled: "Cancelled",
  running: "Running",
}[status] || (status ? String(status) : "—"));

/* ------------------------------------------------------------------ */
/* API                                                                 */
/* ------------------------------------------------------------------ */
async function api(path, options = {}) {
  const headers = { Accept: "application/json", ...(options.headers || {}) };
  let body = options.body;
  if (body !== undefined && typeof body !== "string") {
    body = JSON.stringify(body);
    headers["Content-Type"] = "application/json";
  }
  let response;
  try {
    response = await fetch(path, { cache: "no-store", ...options, headers, body });
  } catch (error) {
    setConnection(false);
    throw new Error("Cannot reach the DayVault server.");
  }
  let payload = null;
  try {
    payload = await response.json();
  } catch (error) {
    payload = null;
  }
  if (!response.ok) {
    const message = (payload && payload.error) || `Request failed (${response.status}).`;
    if (response.status === 409) setConnection(true);
    throw new Error(message);
  }
  setConnection(true);
  return payload;
}

function setConnection(online) {
  state.apiOnline = online;
  const node = $("connState");
  const label = $("connLabel");
  if (!node || !label) return;
  if (online) {
    if (state.live) {
      node.className = "conn conn--on";
      label.textContent = "Live";
    } else {
      node.className = "conn";
      label.textContent = "Polling";
    }
  } else {
    node.className = "conn conn--off";
    label.textContent = "Offline";
  }
}

function toast(message, kind = "info") {
  const node = $("toast");
  if (!node) return;
  node.textContent = message;
  node.className = `toast${kind === "error" ? " toast--error" : kind === "success" ? " toast--success" : ""}`;
  node.hidden = false;
  window.clearTimeout(state.toastTimer);
  state.toastTimer = window.setTimeout(() => {
    node.hidden = true;
  }, 4200);
}

/* ------------------------------------------------------------------ */
/* Status rendering                                                    */
/* ------------------------------------------------------------------ */
function scheduleRefresh() {
  window.clearTimeout(state.refreshTimer);
  state.refreshTimer = window.setTimeout(() => {
    refreshStatus().catch(() => {});
    loadUploads().catch(() => {});
    loadHistory().catch(() => {});
  }, 300);
}

async function refreshStatus() {
  const data = await api("/api/status");
  state.status = data;
  renderStatus(data);
}

function renderStatus(data) {
  const sync = data.sync || {};
  const scheduler = data.scheduler || {};
  const system = data.system || {};
  const metrics = data.metrics || {};
  const settings = data.settings || {};
  const engine = sync.engine || {};

  $("versionLabel").textContent = data.version ? `v${data.version}` : "v—";

  const currentState = sync.state || "idle";
  const pill = $("statePill");
  pill.textContent = STATE_LABELS[currentState] || currentState;
  pill.className = `pill pill--${currentState}`;

  const active = Boolean(sync.active);
  const paused = Boolean(sync.paused) || currentState === "paused";
  const current = sync.current_item || null;

  const auth = $("authBanner");
  if (sync.auth_required) {
    const provider = sync.auth_required === "telegram" ? "Telegram" : "iCloud";
    auth.textContent = `${provider} reauthentication required — see activity`;
    auth.title = sync.last_error || "";
    auth.hidden = false;
  } else {
    auth.hidden = true;
  }

  let title = "Standing by";
  let sub = "Automatic backups are off.";
  if (currentState === "preparing") {
    title = "Preparing backup";
    sub = "Connecting to iCloud and Telegram…";
  } else if (currentState === "running") {
    title = "Backing up your library";
    sub = current ? `${current.filename}` : "Scanning iCloud Photos…";
  } else if (currentState === "pausing" || paused) {
    title = "Paused";
    sub = sync.pause_reason === "battery" || sync.pause_reason === "power"
      ? "Waiting for power conditions to recover."
      : sync.pause_reason === "network"
        ? "Waiting for a network connection."
        : "Resume when you are ready.";
  } else if (currentState === "cancelling") {
    title = "Cancelling";
    sub = "Finishing the current step safely…";
  } else if (currentState === "completed") {
    title = sync.items_failed ? "Backup finished with warnings" : "Backup complete";
    sub = `${fmtNumber(sync.items_uploaded)} uploaded · ${fmtNumber(sync.items_skipped)} skipped · ${fmtNumber(sync.items_failed)} failed`;
  } else if (currentState === "failed") {
    title = "Backup needs attention";
    sub = sync.last_error || "The last session failed.";
  } else if (currentState === "cancelled") {
    title = "Backup cancelled";
    sub = "The last session was stopped before completion.";
  } else if (settings.auto_sync_enabled) {
    title = "Standing by";
    sub = scheduler.next_run_at
      ? `Next automatic backup ${fmtRelative(scheduler.next_run_at)}.`
      : "Automatic backups are enabled.";
  }
  $("heroTitle").textContent = title;
  $("heroSub").textContent = sub;

  const startBtn = $("startBtn");
  startBtn.disabled = active;
  startBtn.hidden = active;
  startBtn.classList.toggle("is-busy", currentState === "preparing");
  const pauseBtn = $("pauseBtn");
  pauseBtn.hidden = !active || paused || currentState === "cancelling";
  pauseBtn.disabled = currentState === "pausing";
  const resumeBtn = $("resumeBtn");
  resumeBtn.hidden = !(paused || currentState === "pausing");
  const cancelBtn = $("cancelBtn");
  cancelBtn.hidden = !active;
  cancelBtn.disabled = currentState === "cancelling";
  $("retryBtn").disabled = active;

  const progressBlock = $("progressBlock");
  const showProgress = active || Boolean(current);
  progressBlock.hidden = !showProgress;
  if (showProgress) {
    $("currentFile").textContent = current ? current.filename : "Scanning iCloud Photos…";
    $("currentStage").textContent = current ? stageLabel(current.stage) : "Discovery";
    const itemPercent = current && typeof current.percent === "number" ? current.percent : 0;
    $("itemPercent").textContent = current && typeof current.percent === "number"
      ? `${itemPercent.toFixed(0)}%`
      : "—";
    $("itemBar").style.width = `${Math.max(0, Math.min(100, itemPercent))}%`;
    const overall = typeof sync.overall_percent === "number" ? sync.overall_percent : 0;
    $("overallPercent").textContent = `${overall.toFixed(0)}%`;
    $("overallBar").style.width = `${Math.max(0, Math.min(100, overall))}%`;
    $("overallLabel").textContent = sync.items_pending
      ? `${fmtNumber(sync.items_processed)} of ${fmtNumber(sync.items_pending)} pending items`
      : "Session progress";
  }

  $("sessionUploaded").textContent = fmtNumber(sync.items_uploaded || 0);
  $("sessionSkipped").textContent = fmtNumber(sync.items_skipped || 0);
  $("sessionFailed").textContent = fmtNumber(sync.items_failed || 0);
  $("sessionBytes").textContent = fmtBytes(sync.bytes_transferred || 0);

  const nextRun = $("nextRun");
  if (settings.auto_sync_enabled && scheduler.next_run_at) {
    const seconds = scheduler.next_run_in_seconds;
    nextRun.textContent = seconds === null || seconds === undefined
      ? fmtTime(scheduler.next_run_at)
      : fmtRelative(scheduler.next_run_at);
    nextRun.title = fmtTime(scheduler.next_run_at);
  } else if (settings.auto_sync_enabled) {
    nextRun.textContent = "Not scheduled";
    nextRun.title = scheduler.last_skip_reason || "";
  } else {
    nextRun.textContent = "Off";
    nextRun.title = "Enable automatic backups in the Schedule card.";
  }

  const report = $("lastReport");
  if (sync.report && !active) {
    report.textContent = sync.report;
    report.hidden = false;
  } else {
    report.hidden = true;
  }

  /* metrics */
  const lastSuccess = metrics.last_success_timestamp || null;
  $("metricTotal").textContent = fmtNumber(metrics.total || 0);
  $("metricBreakdown").textContent = `${fmtNumber(metrics.photos || 0)} photos · ${fmtNumber(metrics.videos || 0)} videos`;
  $("metricBytes").textContent = fmtBytes(metrics.bytes || 0);
  $("metricLast").textContent = lastSuccess ? fmtRelative(lastSuccess) : "—";
  $("metricLast").title = lastSuccess ? fmtTime(lastSuccess) : "";
  $("metricLastSub").textContent = lastSuccess ? fmtTime(lastSuccess) : "No completed run yet";
  const failedCount = Number(metrics.failed || 0) + Number(metrics.pending || 0);
  $("metricFailed").textContent = fmtNumber(failedCount);
  $("metricFailedSub").textContent = `${fmtNumber(metrics.failed || 0)} failed · ${fmtNumber(metrics.pending || 0)} pending`;

  /* system */
  const power = system.power || {};
  const source = power.source || "Unknown";
  $("sysPower").textContent = source === "AC" ? "Power adapter" : source === "Battery" ? "Battery" : "Unknown";
  const battery = power.battery_percent;
  $("sysBattery").textContent = battery === null || battery === undefined
    ? "—"
    : `${battery}%${power.charging ? " · charging" : source === "Battery" ? " · discharging" : ""}`;
  $("sysLpm").textContent = power.low_power_mode === true ? "On" : power.low_power_mode === false ? "Off" : "Unknown";
  $("sysNetwork").textContent = system.network === "online" ? "Online" : system.network === "offline" ? "Offline" : "Unknown";
  const disk = system.disk || {};
  $("sysDisk").textContent = disk.available ? `${fmtBytes(disk.free_bytes)} free` : "Unavailable";
  const staging = system.staging || {};
  const stagingState = staging.state || "unknown";
  if (staging.file_count) {
    $("sysStaging").textContent = `${fmtBytes(staging.size_bytes)} · ${stagingState}`;
    $("sysStaging").title = `${staging.file_count} file(s), ${staging.transient_files || 0} app-owned transient file(s)`;
  } else {
    $("sysStaging").textContent = stagingState === "clean" ? "Clean" : "—";
    $("sysStaging").title = "";
  }
  $("sysTelegram").textContent = engine.telegram_connected
    ? `Connected${engine.telegram_account ? ` · ${engine.telegram_account}` : ""}`
    : "Not connected";
  $("sysIcloud").textContent = engine.icloud_authenticated ? "Authenticated" : "Reauthentication required";

  /* uploads count marker in history not needed */
  $("saveHint").textContent = state.dirty ? "Unsaved changes." : "Changes apply immediately.";
}

/* ------------------------------------------------------------------ */
/* Settings                                                            */
/* ------------------------------------------------------------------ */
function fillSelect(select, options, value) {
  select.replaceChildren();
  (options || []).forEach((option) => {
    const node = document.createElement("option");
    node.value = option.value;
    node.textContent = option.label;
    if (option.value === value) node.selected = true;
    select.appendChild(node);
  });
}

function renderSettings(payload) {
  const settings = payload.settings || {};
  const options = payload.options || {};
  state.settings = settings;
  state.options = options;

  fillSelect($("scheduleSelect"), options.schedules, settings.schedule);
  fillSelect($("uploadModeSelect"), options.upload_modes, settings.upload_mode);
  fillSelect($("mediaTypeSelect"), options.media_types, settings.media_type);

  $("autoSyncToggle").checked = Boolean(settings.auto_sync_enabled);
  $("maxItemsInput").value = settings.max_items_per_session ?? 0;
  $("batteryThresholdInput").value = settings.battery_threshold ?? 20;
  $("maxRetriesInput").value = settings.max_retries ?? 3;
  $("batteryPauseToggle").checked = Boolean(settings.battery_pause_enabled);
  $("lowPowerToggle").checked = Boolean(settings.low_power_mode_pause_enabled);
  $("resumeAcToggle").checked = Boolean(settings.resume_on_ac);
  $("notificationsToggle").checked = Boolean(settings.notifications_enabled);
  $("verifyToggle").checked = Boolean(settings.verify_after_upload);
  $("dryRunToggle").checked = Boolean(settings.dry_run);
  state.dirty = false;
  $("saveHint").textContent = "Changes apply immediately.";
}

async function loadSettings() {
  const payload = await api("/api/settings");
  renderSettings(payload);
}

function collectSettings() {
  return {
    auto_sync_enabled: $("autoSyncToggle").checked,
    schedule: $("scheduleSelect").value,
    upload_mode: $("uploadModeSelect").value,
    media_type: $("mediaTypeSelect").value,
    max_items_per_session: Number.parseInt($("maxItemsInput").value || "0", 10),
    battery_threshold: Number.parseInt($("batteryThresholdInput").value || "20", 10),
    max_retries: Number.parseInt($("maxRetriesInput").value || "0", 10),
    battery_pause_enabled: $("batteryPauseToggle").checked,
    low_power_mode_pause_enabled: $("lowPowerToggle").checked,
    resume_on_ac: $("resumeAcToggle").checked,
    notifications_enabled: $("notificationsToggle").checked,
    verify_after_upload: $("verifyToggle").checked,
    dry_run: $("dryRunToggle").checked,
  };
}

async function saveSettings() {
  const button = $("saveSettingsBtn");
  button.disabled = true;
  try {
    const payload = await api("/api/settings", { method: "PATCH", body: collectSettings() });
    renderSettings(payload);
    toast("Settings saved.", "success");
    scheduleRefresh();
  } catch (error) {
    toast(error.message, "error");
  } finally {
    button.disabled = false;
  }
}

/* ------------------------------------------------------------------ */
/* Uploads                                                             */
/* ------------------------------------------------------------------ */
function makeBadge(text, kind) {
  const span = document.createElement("span");
  span.className = `badge badge--${kind}`;
  span.textContent = text;
  return span;
}

function renderUploads(payload) {
  const body = $("uploadsBody");
  body.replaceChildren();
  const items = payload.items || [];
  if (!items.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 7;
    cell.className = "empty";
    cell.textContent = state.search ? "No backups match your search." : "No backups recorded yet.";
    row.appendChild(cell);
    body.appendChild(row);
  } else {
    items.forEach((item) => {
      const row = document.createElement("tr");

      const fileCell = document.createElement("td");
      const fileWrap = document.createElement("div");
      fileWrap.className = "cell-file";
      const name = document.createElement("strong");
      name.textContent = item.original_filename || "unknown";
      name.title = item.original_filename || "";
      const meta = document.createElement("small");
      meta.textContent = fmtTime(item.capture_date || item.upload_timestamp);
      fileWrap.append(name, meta);
      fileCell.appendChild(fileWrap);
      row.appendChild(fileCell);

      const typeCell = document.createElement("td");
      typeCell.appendChild(
        makeBadge(item.media_type === "video" ? "Video" : "Photo", item.media_type === "video" ? "video" : "photo")
      );
      row.appendChild(typeCell);

      const modeCell = document.createElement("td");
      modeCell.textContent = item.upload_mode === "document" ? "Document" : "Preview";
      row.appendChild(modeCell);

      const sizeCell = document.createElement("td");
      sizeCell.textContent = fmtBytes(item.original_filesize);
      row.appendChild(sizeCell);

      const statusCell = document.createElement("td");
      statusCell.appendChild(makeBadge(statusLabel(item.status), item.status || "pending"));
      row.appendChild(statusCell);

      const deliveredCell = document.createElement("td");
      const delivered = item.uploaded_at || item.upload_timestamp;
      deliveredCell.textContent = fmtTime(delivered);
      deliveredCell.title = item.telegram_message_id ? `Telegram message ${item.telegram_message_id}` : "";
      row.appendChild(deliveredCell);

      const actionCell = document.createElement("td");
      const details = document.createElement("button");
      details.type = "button";
      details.className = "btn btn--small";
      details.textContent = "Details";
      details.addEventListener("click", () => openUploadDetails(item.id));
      actionCell.appendChild(details);
      row.appendChild(actionCell);

      body.appendChild(row);
    });
  }

  const total = payload.total || 0;
  const page = payload.page || 1;
  const pages = payload.pages || 1;
  const start = total === 0 ? 0 : (page - 1) * (payload.limit || state.limit) + 1;
  const end = Math.min(total, page * (payload.limit || state.limit));
  $("uploadsMeta").textContent = total === 0
    ? "No entries"
    : `${fmtNumber(start)}–${fmtNumber(end)} of ${fmtNumber(total)} · page ${page} of ${pages}`;
  $("prevPageBtn").disabled = page <= 1;
  $("nextPageBtn").disabled = page >= pages;
  state.page = page;
}

async function loadUploads() {
  const params = new URLSearchParams({
    page: String(state.page),
    limit: String(state.limit),
    filter: state.filter,
    search: state.search,
    sort: state.sort,
  });
  const payload = await api(`/api/uploads?${params.toString()}`);
  renderUploads(payload);
}

async function openUploadDetails(id) {
  try {
    const payload = await api(`/api/uploads/${id}`);
    const item = payload.item || {};
    const dialog = $("detailDialog");
    $("detailTitle").textContent = item.original_filename || "Backup details";
    const list = $("detailList");
    list.replaceChildren();
    const rows = [
      ["Status", statusLabel(item.status)],
      ["Type", item.media_type === "video" ? "Video" : "Photo"],
      ["Format", item.format || "—"],
      ["Mode", item.upload_mode === "document" ? "Document (lossless)" : "Preview"],
      ["Original size", fmtBytes(item.original_filesize)],
      ["Capture date", fmtTime(item.capture_date)],
      ["Started", fmtTime(item.upload_timestamp)],
      ["Delivered", fmtTime(item.uploaded_at)],
      ["Telegram message", item.telegram_message_id ? String(item.telegram_message_id) : "—"],
      ["Delivered size", fmtBytes(item.telegram_file_size)],
      ["Integrity match", item.integrity_match === null || item.integrity_match === undefined ? "Not checked" : item.integrity_match ? "Yes" : "No"],
      ["Attempts", String(item.attempt_count ?? 1)],
      ["Transient cleanup", item.cleanup_verified === 1 ? "Verified" : item.cleanup_verified === 0 ? "Failed" : "Not recorded"],
      ["Notes", item.notes || "—"],
      ["Last error", item.last_error || "—"],
    ];
    rows.forEach(([label, value]) => {
      const wrap = document.createElement("div");
      const dt = document.createElement("dt");
      dt.textContent = label;
      const dd = document.createElement("dd");
      dd.textContent = value;
      wrap.append(dt, dd);
      list.appendChild(wrap);
    });
    dialog.showModal();
  } catch (error) {
    toast(error.message, "error");
  }
}

/* ------------------------------------------------------------------ */
/* History / activity                                                  */
/* ------------------------------------------------------------------ */
async function loadHistory() {
  const payload = await api("/api/sync/history?limit=12");
  const list = $("historyList");
  list.replaceChildren();
  const sessions = payload.sessions || [];
  if (!sessions.length) {
    const item = document.createElement("li");
    item.className = "empty";
    item.textContent = "No sync sessions yet.";
    list.appendChild(item);
    return;
  }
  sessions.forEach((session) => {
    const item = document.createElement("li");
    const main = document.createElement("div");
    main.className = "history-main";
    const title = document.createElement("strong");
    title.textContent = session.trigger === "scheduled" ? "Scheduled backup" : session.trigger === "retry" ? "Retry failed items" : "Manual backup";
    const sub = document.createElement("small");
    sub.textContent = `${fmtTime(session.started_at)} · ${themed_mode(session)} · ${fmtDuration(session.duration_seconds)}`;
    main.append(title, sub);

    const meta = document.createElement("div");
    meta.className = "history-meta";
    meta.appendChild(makeBadge(statusLabel(session.status), session.status || "pending"));
    const counts = document.createElement("div");
    counts.textContent = `${fmtNumber(session.items_uploaded)} up · ${fmtNumber(session.items_skipped)} skip · ${fmtNumber(session.items_failed)} fail`;
    meta.appendChild(counts);

    item.append(main, meta);
    if (session.report_text) {
      item.addEventListener("click", () => openReport(session));
      item.title = "Click to view the session report";
    }
    list.appendChild(item);
  });
}

function themed_mode(session) {
  const mode = session.mode === "document" ? "Document" : "Preview";
  const media = session.media_type === "videos" ? "videos" : session.media_type === "photos" ? "photos" : "all media";
  return `${mode} · ${media}`;
}

function openReport(session) {
  const dialog = $("detailDialog");
  $("detailTitle").textContent = `Sync report · ${fmtTime(session.started_at)}`;
  const list = $("detailList");
  list.replaceChildren();
  const wrap = document.createElement("div");
  const dt = document.createElement("dt");
  dt.textContent = "Report";
  const dd = document.createElement("dd");
  dd.className = "detail-report";
  dd.textContent = session.report_text || "No report text.";
  wrap.append(dt, dd);
  list.appendChild(wrap);
  dialog.showModal();
}

function eventMessage(event) {
  const data = event.data || {};
  switch (event.type) {
    case "sync_started":
      return `Sync started (${data.trigger || "manual"}${data.dry_run ? ", dry run" : ""}).`;
    case "sync_preflight":
      return data.message || "Preparing…";
    case "sync_inventory":
      return `iCloud inventory: ${fmtNumber(data.discovered)} items, ${fmtNumber(data.pending)} pending.`;
    case "sync_item_started":
      return `Uploading ${data.filename} (${data.media_type}).`;
    case "sync_item_completed":
      return `Delivered ${data.filename}${data.verified ? " — verified" : ""}.`;
    case "sync_progress":
      if (["converting", "uploaded", "cleanup"].includes(data.stage)) {
        return `${stageLabel(data.stage)}${data.filename ? ` · ${data.filename}` : ""}.`;
      }
      return null;
    case "sync_item_retry":
      return `Retrying ${data.filename} after an error (attempt ${data.attempt + 1}).`;
    case "sync_item_failed":
      return `Failed ${data.filename}: ${data.error || "unknown error"}.`;
    case "sync_pausing":
      return data.message || "Pausing after the current item.";
    case "sync_paused":
      return `Paused: ${data.message || data.reason || "waiting"}.`;
    case "sync_resumed":
      return data.message || "Resumed.";
    case "sync_cancel_requested":
      return data.message || "Cancellation requested.";
    case "sync_cancelled":
      return data.message || "Sync cancelled.";
    case "sync_completed":
      return `Sync ${statusLabel(data.status).toLowerCase()} — ${fmtNumber(data.items_uploaded)} uploaded, ${fmtNumber(data.items_failed)} failed.`;
    case "sync_failed":
      return `Sync failed: ${data.error || "unknown error"}.`;
    case "sync_finished":
      return `Sync finished (${statusLabel(data.status)}).`;
    case "auth_required":
      return `${data.provider === "telegram" ? "Telegram" : "iCloud"}: ${data.message}`;
    case "retry_wait":
      return `Telegram rate limit: waiting ${data.seconds}s before retrying ${data.filename || "the upload"}.`;
    case "scheduler_blocked":
      return `Scheduled backup postponed: ${data.reason}.`;
    case "scheduler_started_sync":
      return "Scheduled backup started.";
    case "inventory_refreshed":
      return `Inventory refreshed: ${fmtNumber(data.count)} items, ${fmtNumber(data.pending)} pending.`;
    case "inventory_failed":
      return `Inventory refresh failed: ${data.error}.`;
    case "staging_cleanup":
      return `Transient cleanup removed ${fmtNumber(data.removed)} file(s), ${fmtBytes(data.freed_bytes)} freed.`;
    case "settings_updated":
      return "Settings updated.";
    default:
      return null;
  }
}

function addActivity(event) {
  const message = eventMessage(event);
  if (!message) return;
  state.activity.unshift({ message, level: event.level || "info", timestamp: event.timestamp });
  if (state.activity.length > 100) state.activity.length = 100;
  renderActivity();
}

function renderActivity() {
  const list = $("activityList");
  list.replaceChildren();
  if (!state.activity.length) {
    const empty = document.createElement("li");
    empty.className = "activity-empty";
    empty.textContent = "Waiting for events…";
    list.appendChild(empty);
    return;
  }
  state.activity.forEach((entry) => {
    const item = document.createElement("li");
    item.className = `activity--${entry.level}`;
    const time = document.createElement("span");
    time.className = "activity-time";
    time.textContent = fmtClock(entry.timestamp);
    const text = document.createElement("span");
    text.className = "activity-text";
    text.textContent = entry.message;
    item.append(time, text);
    list.appendChild(item);
  });
}

async function loadRecentEvents() {
  try {
    const payload = await api("/api/events/recent?limit=40");
    const events = (payload.events || []).slice().reverse();
    state.activity = [];
    events.forEach((event) => {
      const message = eventMessage(event);
      if (message) state.activity.push({ message, level: event.level || "info", timestamp: event.timestamp });
    });
    renderActivity();
  } catch (error) {
    /* Activity history is non-critical. */
  }
}

/* ------------------------------------------------------------------ */
/* Server-sent events                                                  */
/* ------------------------------------------------------------------ */
function connectEvents() {
  if (typeof EventSource === "undefined") return;
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  const source = new EventSource("/api/sync/events");
  state.eventSource = source;

  source.onopen = () => {
    state.live = true;
    setConnection(true);
  };

  source.onmessage = (message) => {
    if (!message.data) return;
    let event;
    try {
      event = JSON.parse(message.data);
    } catch (error) {
      return;
    }
    if (message.lastEventId) state.lastEventId = message.lastEventId;
    addActivity(event);
    if (["sync_started", "sync_inventory", "sync_completed", "sync_failed", "sync_finished", "sync_paused", "sync_resumed", "auth_required", "sync_cancelled"].includes(event.type)) {
      scheduleRefresh();
    }
    if (["sync_completed", "sync_failed", "sync_finished", "settings_updated", "staging_cleanup", "inventory_refreshed"].includes(event.type)) {
      loadHistory().catch(() => {});
    }
  };

  source.onerror = () => {
    state.live = false;
    setConnection(state.apiOnline);
    /* EventSource reconnects automatically. */
  };
}

/* ------------------------------------------------------------------ */
/* Actions                                                             */
/* ------------------------------------------------------------------ */
async function postAction(path, successMessage) {
  try {
    await api(path, { method: "POST" });
    if (successMessage) toast(successMessage, "success");
    scheduleRefresh();
  } catch (error) {
    toast(error.message, "error");
  }
}

async function startBackup() {
  const button = $("startBtn");
  button.classList.add("is-busy");
  button.disabled = true;
  try {
    await api("/api/sync/start", { method: "POST" });
    toast("Backup started.", "success");
    scheduleRefresh();
  } catch (error) {
    toast(error.message, "error");
  } finally {
    button.classList.remove("is-busy");
    button.disabled = false;
    if (state.status && state.status.sync) renderStatus(state.status);
  }
}

async function cleanupStaging() {
  if (!window.confirm("Remove only DayVault-owned transient files currently in staging?")) return;
  try {
    const result = await api("/api/staging/cleanup", { method: "POST" });
    toast(`${result.removed} file(s) removed, ${fmtBytes(result.freed_bytes)} freed.`, result.ok ? "success" : "error");
    scheduleRefresh();
  } catch (error) {
    toast(error.message, "error");
  }
}

/* ------------------------------------------------------------------ */
/* Wiring                                                              */
/* ------------------------------------------------------------------ */
function markDirty() {
  state.dirty = true;
  $("saveHint").textContent = "Unsaved changes.";
}

function bindEvents() {
  $("startBtn").addEventListener("click", startBackup);
  $("pauseBtn").addEventListener("click", () => postAction("/api/sync/pause", "Pausing after the current item."));
  $("resumeBtn").addEventListener("click", () => postAction("/api/sync/resume", "Resumed."));
  $("cancelBtn").addEventListener("click", () => {
    if (window.confirm("Cancel the running backup? The current step will finish safely.")) {
      postAction("/api/sync/cancel", "Cancellation requested.");
    }
  });
  $("retryBtn").addEventListener("click", async () => {
    try {
      await api("/api/sync/retry-failed", { method: "POST" });
      toast("Retrying failed items.", "success");
      scheduleRefresh();
    } catch (error) {
      toast(error.message, "error");
    }
  });
  $("saveSettingsBtn").addEventListener("click", saveSettings);
  $("refreshSystemBtn").addEventListener("click", () => {
    refreshStatus().then(() => toast("System status refreshed.")).catch((error) => toast(error.message, "error"));
  });
  $("inventoryBtn").addEventListener("click", async () => {
    try {
      await api("/api/inventory/refresh", { method: "POST" });
      toast("Inventory refresh started. Watch the activity feed.", "success");
    } catch (error) {
      toast(error.message, "error");
    }
  });
  $("cleanupBtn").addEventListener("click", cleanupStaging);
  $("notifyTestBtn").addEventListener("click", async () => {
    try {
      await api("/api/notifications/test", { method: "POST" });
      toast("Test notification sent.", "success");
    } catch (error) {
      toast(error.message, "error");
    }
  });
  $("refreshHistoryBtn").addEventListener("click", () => loadHistory().then(() => toast("History refreshed.")).catch((error) => toast(error.message, "error")));
  $("clearActivityBtn").addEventListener("click", () => {
    state.activity = [];
    renderActivity();
  });

  document.querySelectorAll(".chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      document.querySelectorAll(".chip").forEach((node) => node.classList.remove("is-active"));
      chip.classList.add("is-active");
      state.filter = chip.dataset.filter || "all";
      state.page = 1;
      loadUploads().catch((error) => toast(error.message, "error"));
    });
  });

  $("searchInput").addEventListener("input", (event) => {
    const value = event.target.value || "";
    window.clearTimeout(state.searchTimer);
    state.searchTimer = window.setTimeout(() => {
      state.search = value.trim();
      state.page = 1;
      loadUploads().catch((error) => toast(error.message, "error"));
    }, 300);
  });

  $("prevPageBtn").addEventListener("click", () => {
    if (state.page > 1) {
      state.page -= 1;
      loadUploads().catch((error) => toast(error.message, "error"));
    }
  });
  $("nextPageBtn").addEventListener("click", () => {
    state.page += 1;
    loadUploads().catch((error) => toast(error.message, "error"));
  });

  [
    "scheduleSelect", "uploadModeSelect", "mediaTypeSelect", "maxItemsInput",
    "batteryThresholdInput", "maxRetriesInput",
  ].forEach((id) => $(id).addEventListener("change", markDirty));
  [
    "batteryPauseToggle", "lowPowerToggle", "resumeAcToggle", "notificationsToggle",
    "verifyToggle", "dryRunToggle", "autoSyncToggle",
  ].forEach((id) => $(id).addEventListener("change", markDirty));

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refreshStatus().catch(() => {});
      loadUploads().catch(() => {});
    }
  });
}

async function boot() {
  bindEvents();
  setConnection(false);
  try {
    await Promise.all([loadSettings(), refreshStatus(), loadUploads(), loadHistory()]);
  } catch (error) {
    toast(error.message, "error");
  }
  loadRecentEvents();
  connectEvents();

  window.setInterval(() => {
    if (!document.hidden) refreshStatus().catch(() => {});
  }, 5000);
  window.setInterval(() => {
    if (!document.hidden && !(state.status && state.status.sync && state.status.sync.active)) {
      loadUploads().catch(() => {});
      loadHistory().catch(() => {});
    }
  }, 15000);
}

document.addEventListener("DOMContentLoaded", boot);
