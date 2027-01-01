/**
 * DAYVAULT FRONTEND APPLICATION CONTROLLER
 * Vanilla JS · Zero External Dependencies · Real Backend & SSE Driven
 */

(() => {
  'use strict';

  /**
   * 1. CENTRALIZED BACKEND CONTRACT ADAPTER
   * Maps DayVault REST endpoints & SSE event keys without breaking existing Python routes.
   */
  const DAYVAULT_CONFIG = {
    endpoints: {
      status: '/api/status',
      syncStart: '/api/sync/start',
      syncPause: '/api/sync/pause',
      syncResume: '/api/sync/resume',
      syncCancel: '/api/sync/cancel',
      autoSync: '/api/sync/auto',
      ledger: '/api/ledger',
      health: '/api/health',
      settings: '/api/settings',
      sourcesStatus: '/api/sources/status',
      gphotosConnect: '/api/gphotos/connect',
      tgStatus: '/api/auth/telegram/status',
      tgKeys: '/api/auth/telegram/keys',
      tgQr: '/api/auth/telegram/qr',
      tgPhone: '/api/auth/telegram/phone',
      tgCode: '/api/auth/telegram/code',
      tgPassword: '/api/auth/telegram/password',
      tgCancel: '/api/auth/telegram/cancel',
      icStatus: '/api/auth/icloud/status',
      icStart: '/api/auth/icloud/start',
      ic2fa: '/api/auth/icloud/2fa',
      ic2saSend: '/api/auth/icloud/2sa/send',
      ic2saVerify: '/api/auth/icloud/2sa/verify',
      icCancel: '/api/auth/icloud/cancel',
      daemonStatus: '/api/daemon/status',
      daemonInstall: '/api/daemon/install',
      daemonUninstall: '/api/daemon/uninstall',
      eventsRecent: '/api/events/recent',
      eventsStream: '/api/events',
    },
    ledgerPageSize: 10,
    maxActivityItems: 120,
  };

  /**
   * 2. APPLICATION STATE STORE
   */
  const state = {
    systemState: 'idle', // 'idle' | 'initiating' | 'syncing' | 'paused' | 'cancelling' | 'error'
    sseConnected: false,
    autoScrollActivity: true,
    activityCount: 0,
    lastFilename: '',
    ledger: {
      page: 1,
      totalPages: 1,
      totalRecords: 0,
      query: '',
      records: [],
    },
    settings: {
      original: {},
    },
    settingsReturnFocus: null,
    lastFocusedElement: null,
    sourcesInfo: {},
    profile: null,
    step: null,
    status: {},
    syncActionPending: false,
    autoActionPending: false,
    gphotosScopePending: false,
    accountsOnline: false,
    gphotosAuthInProgress: false,
  };

  /**
   * 3. DOM ELEMENT REGISTRY
   */
  const dom = {
    body: document.body,
    header: document.getElementById('appHeader'),
    connectionPill: document.getElementById('connectionPill'),
    connectionLabel: document.getElementById('connectionLabel'),
    engineStatePill: document.getElementById('engineStatePill'),
    engineStateLabel: document.getElementById('engineStateLabel'),
    lastSyncSummary: document.getElementById('lastSyncSummary'),

    // Banner
    bannerSlot: document.getElementById('systemBannerSlot'),
    banner: document.getElementById('systemBanner'),
    bannerTitle: document.getElementById('systemBannerTitle'),
    bannerDesc: document.getElementById('systemBannerDesc'),
    bannerActionBtn: document.getElementById('systemBannerActionBtn'),
    bannerDismissBtn: document.getElementById('systemBannerDismissBtn'),

    // Hero Controls
    syncNowBtn: document.getElementById('syncNowBtn'),
    syncNowLabel: document.getElementById('syncNowLabel'),
    cancelSyncBtn: document.getElementById('cancelSyncBtn'),
    cancelSyncLabel: document.getElementById('cancelSyncLabel'),
    // Sync Panel
    syncWorkstation: document.getElementById('syncWorkstation'),
    currentPhaseBadge: document.getElementById('currentPhaseBadge'),
    cleanupSignatureBadge: document.getElementById('cleanupSignatureBadge'),
    cleanupSignatureMeta: document.getElementById('cleanupSignatureMeta'),
    activeFileMediaIcon: document.getElementById('activeFileMediaIcon'),
    activeFilename: document.getElementById('activeFilename'),
    activeFileType: document.getElementById('activeFileType'),
    activeFileSize: document.getElementById('activeFileSize'),
    activeFileHash: document.getElementById('activeFileHash'),
    syncSpeedValue: document.getElementById('syncSpeedValue'),
    syncCompletedValue: document.getElementById('syncCompletedValue'),
    syncRemainingValue: document.getElementById('syncRemainingValue'),
    syncEtaValue: document.getElementById('syncEtaValue'),
    progressStatusText: document.getElementById('progressStatusText'),
    progressPercentText: document.getElementById('progressPercentText'),
    syncProgressTrack: document.getElementById('syncProgressTrack'),
    syncProgressFill: document.getElementById('syncProgressFill'),
    pipelineStepper: document.getElementById('pipelineStepper'),
    sessionCompleteCard: document.getElementById('sessionCompleteCard'),
    sessionCompleteTitle: document.getElementById('sessionCompleteTitle'),
    sessionCompleteSummary: document.getElementById('sessionCompleteSummary'),

    // Activity Feed
    activityPanel: document.getElementById('activityPanel'),
    activityTimeline: document.getElementById('activityTimeline'),
    activityEmptyState: document.getElementById('activityEmptyState'),
    activityEventCount: document.getElementById('activityEventCount'),
    toggleAutoScrollBtn: document.getElementById('toggleAutoScrollBtn'),
    autoScrollDot: document.getElementById('autoScrollDot'),
    clearActivityBtn: document.getElementById('clearActivityBtn'),
    collapseActivityBtn: document.getElementById('collapseActivityBtn'),
    activityFeedBody: document.getElementById('activityFeedBody'),

    // Health Panel
    healthLastChecked: document.getElementById('healthLastChecked'),
    refreshHealthBtn: document.getElementById('refreshHealthBtn'),
    healthList: document.getElementById('healthList'),

    // Ledger
    ledgerTotalCount: document.getElementById('ledgerTotalCount'),
    ledgerSearchInput: document.getElementById('ledgerSearchInput'),
    ledgerSearchClearBtn: document.getElementById('ledgerSearchClearBtn'),
    ledgerSearchSpinner: document.getElementById('ledgerSearchSpinner'),
    ledgerTableBody: document.getElementById('ledgerTableBody'),
    ledgerSkeleton: document.getElementById('ledgerSkeleton'),
    ledgerEmptyState: document.getElementById('ledgerEmptyState'),
    ledgerEmptyTitle: document.getElementById('ledgerEmptyTitle'),
    ledgerEmptySub: document.getElementById('ledgerEmptySub'),
    ledgerResetFiltersBtn: document.getElementById('ledgerResetFiltersBtn'),
    ledgerRangeText: document.getElementById('ledgerRangeText'),
    ledgerPrevBtn: document.getElementById('ledgerPrevBtn'),
    ledgerNextBtn: document.getElementById('ledgerNextBtn'),
    ledgerPageNumbers: document.getElementById('ledgerPageNumbers'),

    // Detail Drawer
    recordDrawerBackdrop: document.getElementById('recordDrawerBackdrop'),
    recordDrawer: document.getElementById('recordDrawer'),
    closeRecordDrawerBtn: document.getElementById('closeRecordDrawerBtn'),
    recordDrawerTitle: document.getElementById('recordDrawerTitle'),
    recordDrawerStatusBadge: document.getElementById('recordDrawerStatusBadge'),
    recordDrawerVerificationSub: document.getElementById('recordDrawerVerificationSub'),
    detailFilename: document.getElementById('detailFilename'),
    detailMediaType: document.getElementById('detailMediaType'),
    detailFileSize: document.getElementById('detailFileSize'),
    detailTimestamp: document.getElementById('detailTimestamp'),
    detailSha256: document.getElementById('detailSha256'),
    detailTelegramId: document.getElementById('detailTelegramId'),
    detailCopyHashBtn: document.getElementById('detailCopyHashBtn'),
    detailCopyMsgIdBtn: document.getElementById('detailCopyMsgIdBtn'),
    detailErrorBox: document.getElementById('detailErrorBox'),
    detailErrorText: document.getElementById('detailErrorText'),

    // Settings Modal
    openSettingsBtn: document.getElementById('openSettingsBtn'),
    themeToggleBtn: document.getElementById('themeToggleBtn'),
    closeSettingsBtn: document.getElementById('closeSettingsBtn'),
    settingsBackdrop: document.getElementById('settingsBackdrop'),
    settingsModal: document.getElementById('settingsModal'),
    settingsForm: document.getElementById('settingsForm'),
    settingsActiveTabTitle: document.getElementById('settingsActiveTabTitle'),
    settingsDirtyStatus: document.getElementById('settingsDirtyStatus'),
    discardSettingsBtn: document.getElementById('discardSettingsBtn'),
    saveSettingsBtn: document.getElementById('saveSettingsBtn'),
    saveSettingsBtnLabel: document.getElementById('saveSettingsBtnLabel'),

    // Toast Region
    toastViewport: document.getElementById('toastViewport'),
  };

  /**
   * 3B. COLOR THEME SYSTEM (Dark / Light / System)
   */
  const THEME_STORAGE_KEY = 'dayvault.theme';
  const colorSchemeQuery = window.matchMedia('(prefers-color-scheme: dark)');

  function readStoredTheme() {
    try {
      const stored = localStorage.getItem(THEME_STORAGE_KEY);
      if (stored === 'dark' || stored === 'light' || stored === 'system') return stored;
    } catch {
      /* ignore */
    }
    return 'dark';
  }

  function resolveTheme(preference) {
    if (preference === 'dark') return 'dark';
    if (preference === 'light') return 'light';
    return colorSchemeQuery.matches ? 'dark' : 'light';
  }

  function applyTheme(preference, options = {}) {
    const resolved = resolveTheme(preference);
    const root = document.documentElement;

    root.dataset.theme = resolved;
    root.dataset.themePreference = preference;

    const themeMeta = document.querySelector('meta[name="theme-color"]');
    if (themeMeta) {
      themeMeta.setAttribute('content', resolved === 'light' ? '#F4F6F9' : '#090B10');
    }

    if (options.persist !== false) {
      try {
        localStorage.setItem(THEME_STORAGE_KEY, preference);
      } catch {
        /* ignore */
      }
    }

    const group = document.getElementById('themePreferenceGroup');
    if (group) {
      const buttons = Array.from(group.querySelectorAll('[data-theme-value]'));
      buttons.forEach((btn, idx) => {
        const active = btn.dataset.themeValue === preference;
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-checked', String(active));
        if (active) group.style.setProperty('--active-index', String(idx));
      });
    }

    if (dom.themeToggleBtn) {
      const nextTitle = resolved === 'light' ? 'Switch to Dark Mode' : 'Switch to Light Mode';
      dom.themeToggleBtn.setAttribute('title', nextTitle);
      dom.themeToggleBtn.setAttribute('aria-label', nextTitle);
    }

    if (options.toast) {
      const label = resolved === 'light' ? 'Light mode enabled' : 'Dark mode enabled';
      showToast({ title: label, variant: 'info', duration: 1800 });
    }
  }

  function initTheme() {
    const stored = readStoredTheme();
    applyTheme(stored, { persist: false });

    if (dom.themeToggleBtn) {
      dom.themeToggleBtn.addEventListener('click', () => {
        const currentResolved = document.documentElement.dataset.theme || 'dark';
        const next = currentResolved === 'light' ? 'dark' : 'light';
        applyTheme(next, { toast: true });
      });
    }

    const group = document.getElementById('themePreferenceGroup');
    if (group) {
      const buttons = Array.from(group.querySelectorAll('[data-theme-value]'));
      buttons.forEach((btn) => {
        btn.addEventListener('click', () => {
          const val = btn.dataset.themeValue;
          applyTheme(val, { toast: true });
        });
      });
    }

    const onSystemThemeChange = () => {
      if (readStoredTheme() === 'system') {
        applyTheme('system', { persist: false });
      }
    };

    if (typeof colorSchemeQuery.addEventListener === 'function') {
      colorSchemeQuery.addEventListener('change', onSystemThemeChange);
    } else if (typeof colorSchemeQuery.addListener === 'function') {
      colorSchemeQuery.addListener(onSystemThemeChange);
    }

    window.DayVaultTheme = {
      get preference() {
        return readStoredTheme();
      },
      get resolved() {
        return document.documentElement.dataset.theme || 'dark';
      },
      setPreference(next, options) {
        return applyTheme(next, options);
      },
    };
  }

  // Pre-apply theme synchronously to prevent visual flicker
  applyTheme(readStoredTheme(), { persist: false });

  /**
   * 4. FORMATTING & MOTION UTILITIES
   */
  const prefersReducedMotion = () =>
    window.DayVaultMotion
      ? window.DayVaultMotion.isReduced()
      : window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function formatBytes(bytes) {
    const num = Number(bytes);
    if (!Number.isFinite(num) || num <= 0) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    const idx = Math.min(Math.floor(Math.log(num) / Math.log(1024)), units.length - 1);
    const value = num / Math.pow(1024, idx);
    return `${value.toFixed(idx === 0 ? 0 : value >= 100 ? 0 : 1)} ${units[idx]}`;
  }

  function formatDuration(seconds) {
    const s = Number(seconds);
    if (!Number.isFinite(s) || s <= 0) return '--:--';
    const mins = Math.floor(s / 60);
    const rem = Math.floor(s % 60);
    return `${String(mins).padStart(2, '0')}:${String(rem).padStart(2, '0')}`;
  }

  function formatTime(isoOrDate) {
    const d = isoOrDate ? new Date(isoOrDate) : new Date();
    if (Number.isNaN(d.getTime())) return String(isoOrDate || '');
    return d.toLocaleTimeString([], { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

  function formatDateTime(isoOrDate) {
    if (!isoOrDate) return '--';
    const d = new Date(isoOrDate);
    if (Number.isNaN(d.getTime())) return String(isoOrDate);
    const now = new Date();
    const isToday =
      d.getDate() === now.getDate() &&
      d.getMonth() === now.getMonth() &&
      d.getFullYear() === now.getFullYear();
    const timeStr = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: true });
    if (isToday) return `Today, ${timeStr}`;
    const dateStr = d.toLocaleDateString([], { month: 'short', day: 'numeric' });
    return `${dateStr}, ${timeStr}`;
  }

  /**
   * Smooth RAF Numerical Counter Animation
   * Only runs when target value differs from cached value and tab is visible.
   */
  const activeAnimations = new WeakMap();

  /**
   * 5. TOAST NOTIFICATION ENGINE
   */
  function showToast({ title, message = '', variant = 'info', duration = 4200 }) {
    if (!dom.toastViewport) return;

    // Prevent toast overflow chaos (max 3 visible)
    while (dom.toastViewport.children.length >= 3) {
      dom.toastViewport.firstElementChild.remove();
    }

    const toast = document.createElement('div');
    toast.className = 'toast-item';
    toast.dataset.variant = variant;

    const dot = document.createElement('span');
    dot.className = 'toast-item__dot';

    const content = document.createElement('div');
    content.className = 'toast-item__content';

    const titleEl = document.createElement('div');
    titleEl.className = 'toast-item__title';
    titleEl.textContent = title;
    content.appendChild(titleEl);

    if (message) {
      const descEl = document.createElement('div');
      descEl.className = 'toast-item__desc';
      descEl.textContent = message;
      content.appendChild(descEl);
    }

    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'icon-btn icon-btn--sm';
    closeBtn.setAttribute('aria-label', 'Dismiss notification');
    closeBtn.innerHTML = '<svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.75"><path stroke-linecap="round" d="M3 3l6 6M9 3l-6 6"/></svg>';

    const dismiss = () => {
      toast.classList.add('is-leaving');
      setTimeout(() => toast.remove(), 180);
    };

    closeBtn.addEventListener('click', dismiss);
    toast.append(dot, content, closeBtn);
    dom.toastViewport.appendChild(toast);

    if (duration > 0) {
      setTimeout(dismiss, duration);
    }
  }

  /**
   * 6. SYSTEM STATE & PRIMARY SYNC BUTTON ORCHESTRATION
   */
  const activeBackupStates = new Set(['preparing', 'running', 'pausing', 'paused', 'cancelling']);

  function applyStatus(data) {
    state.status = data;
    const sync = data.sync || {};
    state.systemState = sync.state || data.state || 'idle';
    if (state.systemState === 'syncing') state.systemState = 'running';
    if (state.systemState === 'error') state.systemState = 'failed';
    const active = activeBackupStates.has(state.systemState);
    dom.body.dataset.systemState = state.systemState === 'paused' ? 'paused'
      : active ? 'syncing' : state.systemState === 'failed' ? 'error' : 'idle';
    dom.engineStatePill.dataset.state = dom.body.dataset.systemState;
    dom.engineStateLabel.textContent = state.systemState;
    dom.syncWorkstation.dataset.syncActive = String(active);
    dom.lastSyncSummary.textContent = data.last_sync_summary || '';
    if (data.sync_progress) updateSyncProgressUI(data.sync_progress);
    if (data.metrics) {
      authElement('homeBackupCount').textContent = Number(data.metrics.total || 0).toLocaleString();
      authElement('homeBackupBytes').textContent = formatBytes(data.metrics.bytes || 0);
    }
    const staging = data.system?.staging?.size_bytes;
    authElement('diagnosticStaging').textContent =
      typeof staging === 'number' ? `Temporary files: ${formatBytes(staging)}` : '';
    renderHome();
  }

  /**
   * 8. PIPELINE & ACTIVE FILE TRANSITIONS
   */
  const PIPELINE_ORDER = ['icloud', 'download', 'sha256', 'telegram', 'cleanup'];

  function updatePipelineStage(activeStageName, stageStatus = 'active') {
    const normalizedStage = String(activeStageName || '').toLowerCase();
    const activeIdx = PIPELINE_ORDER.indexOf(normalizedStage);
    const stages = dom.pipelineStepper.querySelectorAll('.pipeline-stage');
    const connectors = dom.pipelineStepper.querySelectorAll('.pipeline-connector__fill');

    stages.forEach((stageEl, idx) => {
      if (activeIdx === -1) {
        stageEl.dataset.state = stageStatus === 'completed' ? 'completed' : 'inactive';
      } else if (idx < activeIdx) {
        stageEl.dataset.state = 'completed';
      } else if (idx === activeIdx) {
        stageEl.dataset.state = stageStatus; // 'active' | 'completed' | 'failed'
      } else {
        stageEl.dataset.state = 'inactive';
      }
    });

    connectors.forEach((connEl, idx) => {
      const isComplete =
        stageStatus === 'completed' && activeIdx === -1
          ? true
          : idx < activeIdx || (idx === activeIdx && stageStatus === 'completed');
      connEl.classList.toggle('is-complete', isComplete);
    });
  }

  function updateSyncProgressUI(payload = {}) {
    const filename = payload.filename || payload.current_file;
    const mediaType = String(payload.media_type || payload.type || '').toLowerCase();
    const fileSize = payload.file_size ?? payload.size_bytes;
    const sha256 = payload.sha256 || payload.checksum;
    const phase = String(payload.phase || payload.stage || 'syncing').toLowerCase();
    const pct = payload.progress ?? payload.percent;
    const speedBps = payload.speed_bps ?? payload.upload_speed;
    const completed = payload.completed_items ?? payload.completed ?? 0;
    const total = payload.total_items ?? payload.total ?? 0;
    const remaining = payload.remaining_items ?? Math.max(0, total - completed);
    const etaSeconds = payload.eta_seconds ?? payload.eta;

    dom.currentPhaseBadge.dataset.phase = phase;
    dom.currentPhaseBadge.textContent = phase.toUpperCase();

    // Smooth File Name Transition when current asset changes
    if (filename && filename !== state.lastFilename) {
      state.lastFilename = filename;
      dom.activeFilename.classList.add('is-switching');
      setTimeout(() => {
        dom.activeFilename.textContent = filename;
        dom.activeFilename.classList.remove('is-switching');
      }, 150);

      // Update icon based on photo vs video
      if (mediaType.includes('video') || /\.(mov|mp4|m4v)$/i.test(filename)) {
        dom.activeFileMediaIcon.innerHTML =
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65"><rect x="2.5" y="5" width="14" height="14" rx="2.5"/><path stroke-linecap="round" stroke-linejoin="round" d="M16.5 10l5-3v10l-5-3v-4z"/></svg>';
      } else {
        dom.activeFileMediaIcon.innerHTML =
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65"><rect x="3" y="4" width="18" height="16" rx="3"/><circle cx="8.5" cy="9.5" r="1.75"/><path stroke-linecap="round" stroke-linejoin="round" d="M21 15l-4.5-4.5L7 20"/></svg>';
      }
    }

    if (mediaType) dom.activeFileType.textContent = mediaType.toUpperCase();
    if (fileSize !== undefined) dom.activeFileSize.textContent = formatBytes(fileSize);
    if (sha256) dom.activeFileHash.textContent = `${sha256.slice(0, 12)}…`;

    // Progress Bar (Real percentage or indeterminate)
    if (typeof pct === 'number' && Number.isFinite(pct)) {
      const clamped = Math.max(0, Math.min(100, pct));
      dom.syncProgressTrack.dataset.indeterminate = 'false';
      dom.syncProgressTrack.setAttribute('aria-valuenow', String(Math.round(clamped)));
      dom.syncProgressFill.style.transform = `scaleX(${clamped / 100})`;
      dom.progressPercentText.textContent = `${Math.round(clamped)}%`;
    } else if (phase === 'downloading' || phase === 'uploading') {
      dom.syncProgressTrack.dataset.indeterminate = 'true';
      dom.progressPercentText.textContent = 'Streaming…';
    }

    if (payload.status_message) {
      dom.progressStatusText.textContent = payload.status_message;
    }

    if (speedBps !== undefined) {
      dom.syncSpeedValue.textContent = `${formatBytes(speedBps)}/s`;
    }
    dom.syncCompletedValue.textContent = `${completed} / ${total}`;
    dom.syncRemainingValue.textContent = `${remaining} items`;
    dom.syncEtaValue.textContent = formatDuration(etaSeconds);

    // Map phase to pipeline stage
    const stageMap = {
      icloud: 'icloud',
      fetching: 'icloud',
      download: 'download',
      downloading: 'download',
      sha256: 'sha256',
      integrity: 'sha256',
      hashing: 'sha256',
      telegram: 'telegram',
      uploading: 'telegram',
      cleanup: 'cleanup',
      purging: 'cleanup',
    };
    if (stageMap[phase]) {
      updatePipelineStage(stageMap[phase], payload.failed ? 'failed' : 'active');
    }

    // Trigger Cleanup Signature Badge ONLY when backend confirms buffer purge
    if (payload.buffer_purged === true || phase === 'cleanup_complete') {
      triggerCleanupConfirmation(payload.remaining_buffer_bytes ?? 0);
    }
  }

  let cleanupBadgeTimer = null;
  function triggerCleanupConfirmation(remainingBytes = 0) {
    updatePipelineStage('cleanup', 'completed');
    dom.cleanupSignatureMeta.textContent = `${formatBytes(remainingBytes)} Remaining`;
    dom.cleanupSignatureBadge.dataset.visible = 'true';
    clearTimeout(cleanupBadgeTimer);
    cleanupBadgeTimer = setTimeout(() => {
      dom.cleanupSignatureBadge.dataset.visible = 'false';
    }, 4500);
  }

  /**
   * 9. LIVE ACTIVITY FEED TIMELINE
   */
  function appendActivityEvent(evt = {}, isFresh = true) {
    const type = String(evt.level || evt.type || evt.phase || 'info').toLowerCase();
    const tag = String(evt.tag || evt.type || evt.event_type || 'SYSTEM').toUpperCase();
    let message = evt.message || evt.description || '';
    if (!message && evt.data) {
      if (typeof evt.data === 'string') {
        message = evt.data;
      } else if (evt.data.message) {
        message = evt.data.message;
      } else if (evt.data.error) {
        message = evt.data.error;
      }
    }
    if (!message) {
      const t = evt.type || evt.event_type || '';
      if (t === 'settings_updated') {
        message = 'Preferences updated and synchronized';
      } else if (t === 'sync_inventory') {
        message = `Media scan: ${evt.discovered ?? evt.data?.discovered ?? 0} found, ${evt.pending ?? evt.data?.pending ?? 0} pending`;
      } else if (t === 'sync_started') {
        message = `Synchronization started (${evt.trigger ?? evt.data?.trigger ?? 'auto'})`;
      } else if (t === 'sync_completed') {
        message = `Session completed (${evt.items_uploaded ?? evt.data?.items_uploaded ?? 0} items uploaded)`;
      } else if (t === 'sync_failed') {
        message = `Sync session notice: ${evt.error ?? evt.data?.error ?? 'Service notification'}`;
      } else if (t === 'file_complete') {
        message = `Uploaded and verified ${evt.filename ?? evt.data?.filename ?? 'asset'}`;
      } else if (t) {
        message = `System notification: ${t}`;
      }
    }
    if (!message) return;

    dom.activityEmptyState.hidden = true;
    state.activityCount += 1;
    dom.activityEventCount.textContent = `${state.activityCount} events`;

    const li = document.createElement('li');
    li.className = isFresh ? 'activity-entry is-fresh' : 'activity-entry';
    li.dataset.type = type;

    const dot = document.createElement('span');
    dot.className = 'activity-entry__dot';

    const head = document.createElement('div');
    head.className = 'activity-entry__head';

    const timeEl = document.createElement('time');
    timeEl.className = 'activity-entry__time tabular-nums';
    timeEl.textContent = formatTime(evt.timestamp);

    const tagEl = document.createElement('span');
    tagEl.className = 'activity-entry__tag';
    tagEl.textContent = tag;

    head.append(timeEl, tagEl);

    const msgEl = document.createElement('p');
    msgEl.className = 'activity-entry__msg';
    msgEl.textContent = message;

    li.append(dot, head, msgEl);

    if (evt.error_details || evt.traceback) {
      const details = document.createElement('details');
      details.className = 'activity-entry__details';
      const summary = document.createElement('summary');
      summary.textContent = 'Inspect diagnostic trace';
      const pre = document.createElement('pre');
      pre.textContent = evt.error_details || evt.traceback;
      details.append(summary, pre);
      li.appendChild(details);
    }

    // Insert newest at top of timeline
    dom.activityTimeline.prepend(li);
    if (isFresh) {
      setTimeout(() => li.classList.remove('is-fresh'), 1400);
    }

    // Cap DOM nodes for performance
    while (dom.activityTimeline.children.length > DAYVAULT_CONFIG.maxActivityItems) {
      dom.activityTimeline.lastElementChild.remove();
    }

    if (state.autoScrollActivity && isFresh) {
      dom.activityFeedBody.scrollTop = 0;
    }
  }

  async function fetchRecentEvents() {
    try {
      const res = await fetch(DAYVAULT_CONFIG.endpoints.eventsRecent);
      if (!res.ok) return;
      const data = await res.json();
      const events = Array.isArray(data.events) ? data.events : [];
      // Events are newest first; reverse so prepend() leaves newest at top
      events.slice().reverse().forEach((evt) => {
        appendActivityEvent(evt, false);
      });
    } catch {
      // Handled silently
    }
  }

  /**
   * 10. MEDIA LEDGER TABLE, COPY INTERACTIONS & DETAIL DRAWER
   */
  let ledgerRequest = 0;

  async function fetchLedger() {
    const revision = ++ledgerRequest;
    dom.ledgerSearchSpinner.hidden = false;
    dom.ledgerSkeleton.hidden = state.ledger.records.length > 0;

    try {
      const params = new URLSearchParams({
        page: String(state.ledger.page),
        limit: String(DAYVAULT_CONFIG.ledgerPageSize),
        q: state.ledger.query,
      });
      const data = await apiJson(`${DAYVAULT_CONFIG.endpoints.ledger}?${params}`);
      if (revision !== ledgerRequest) return;
      state.ledger.records = data.items || [];
      state.ledger.totalRecords = data.total;
      state.ledger.totalPages = data.total_pages;
      renderLedgerTable();
    } catch {
      if (revision !== ledgerRequest) return;
      dom.ledgerEmptyState.hidden = false;
      dom.ledgerEmptyTitle.textContent = 'Could not load recent backups';
      dom.ledgerEmptySub.textContent = 'Try refreshing the page.';
    } finally {
      if (revision === ledgerRequest) {
        dom.ledgerSearchSpinner.hidden = true;
        dom.ledgerSkeleton.hidden = true;
      }
    }
  }

  function renderLedgerTable() {
    const { records, page, totalRecords, totalPages, query } = state.ledger;
    dom.ledgerTotalCount.textContent = `${totalRecords.toLocaleString()} items`;
    dom.ledgerEmptyState.hidden = records.length > 0;
    dom.ledgerEmptyTitle.textContent = query ? 'No matching backups' : 'Your recent backups will appear here';
    dom.ledgerEmptySub.textContent = query ? 'Try a different filename.' : 'After your first backup, you can find your files here and in Gallery.';
    dom.ledgerResetFiltersBtn.hidden = !query;

    const rows = records.map((record) => {
      const row = document.createElement('tr');
      const filename = record.filename || 'Unnamed item';
      const isVideo = record.media_type === 'video';
      const status = record.status;
      const saved = ['uploaded', 'verified', 'verified_preview'].includes(status);
      const statusText = saved ? 'Saved'
        : status === 'failed' ? 'Needs attention'
        : status === 'interrupted' ? 'Interrupted' : 'Waiting';
      row.innerHTML = `
        <td><button type="button" class="backup-file"><span aria-hidden="true">${isVideo ? '▷' : '▧'}</span>${escapeHtml(filename)}</button></td>
        <td><span class="status-badge status-badge--${saved ? 'verified' : 'pending'}">${statusText}</span></td>
        <td class="col-num">${escapeHtml(formatDateTime(record.uploaded_at))}</td>`;
      const fileButton = row.querySelector('button');
      fileButton.addEventListener('click', () => {
        openRecordDrawer(record);
      });
      return row;
    });
    dom.ledgerTableBody.replaceChildren(...rows);
    dom.ledgerRangeText.textContent = records.length
      ? `Showing ${(page - 1) * DAYVAULT_CONFIG.ledgerPageSize + 1}–${(page - 1) * DAYVAULT_CONFIG.ledgerPageSize + records.length} of ${totalRecords.toLocaleString()}`
      : '';
    dom.ledgerPageNumbers.textContent = `Page ${page} of ${totalPages}`;
    dom.ledgerPrevBtn.disabled = page <= 1;
    dom.ledgerNextBtn.disabled = page >= totalPages;
  }

  async function handleCopyInteraction(btnEl, textValue, label = 'Value') {
    if (!textValue) return;
    try {
      await navigator.clipboard.writeText(textValue);
      const originalHtml = btnEl.innerHTML;
      btnEl.classList.add('is-copied');
      btnEl.innerHTML = '<span>✓ Copied</span>';
      showToast({
        title: `${label} copied`,
        message: textValue.length > 28 ? `${textValue.slice(0, 24)}…` : textValue,
        variant: 'success',
        duration: 2400,
      });
      setTimeout(() => {
        btnEl.classList.remove('is-copied');
        btnEl.innerHTML = originalHtml;
      }, 1600);
    } catch {
      showToast({ title: 'Clipboard unavailable', variant: 'warning' });
    }
  }

  function openRecordDrawer(rec) {
    authElement('recordDiagnostics').open = false;
    state.lastFocusedElement = document.activeElement;
    const status = String(rec.status || 'verified').toLowerCase();

    dom.recordDrawerTitle.textContent = rec.filename || rec.name || 'Media Record';
    dom.recordDrawerStatusBadge.className = `status-badge status-badge--${status}`;
    dom.recordDrawerStatusBadge.textContent = status.toUpperCase();
    dom.detailFilename.textContent = rec.filename || rec.name || '--';
    dom.detailMediaType.textContent = (rec.media_type || rec.type || '--').toUpperCase();
    dom.detailFileSize.textContent = formatBytes(rec.file_size ?? rec.size_bytes ?? 0);
    dom.detailTimestamp.textContent = formatDateTime(rec.uploaded_at || rec.timestamp) || '--';
    dom.detailSha256.textContent = rec.sha256 || rec.checksum || 'Not computed';
    dom.detailTelegramId.textContent = rec.telegram_message_id ?? rec.message_id ?? '--';

    dom.detailCopyHashBtn.dataset.copyValue = rec.sha256 || rec.checksum || '';
    dom.detailCopyMsgIdBtn.dataset.copyValue = String(rec.telegram_message_id ?? rec.message_id ?? '');

    if (rec.error_details || rec.error || rec.last_error) {
      dom.detailErrorBox.hidden = false;
      dom.detailErrorText.textContent = rec.error_details || rec.error || rec.last_error;
    } else {
      dom.detailErrorBox.hidden = true;
    }

    const nav = window.DayVaultMotion?.navigation;
    if (nav) {
      nav.open(dom.recordDrawer, {
        backdrop: dom.recordDrawerBackdrop,
        returnFocus: state.lastFocusedElement,
        focus: dom.closeRecordDrawerBtn,
      });
    } else {
      dom.recordDrawerBackdrop.hidden = false;
      dom.recordDrawer.hidden = false;
      dom.closeRecordDrawerBtn.focus();
    }
  }

  function closeRecordDrawer() {
    const nav = window.DayVaultMotion?.navigation;
    if (nav?.isOpen(dom.recordDrawer)) {
      nav.close(dom.recordDrawer, { returnFocus: state.lastFocusedElement });
      return;
    }
    dom.recordDrawerBackdrop.hidden = true;
    dom.recordDrawer.hidden = true;
    if (state.lastFocusedElement) {
      state.lastFocusedElement.focus();
    }
  }

  /**
   * 11. SYSTEM HEALTH DIAGNOSTICS
   */
  function updateHealthUI(health = {}) {
    dom.healthLastChecked.textContent = `Checked ${formatTime(new Date())}`;

    const applyService = (serviceKey, status, descText, badgeText) => {
      const item = dom.healthList.querySelector(`[data-service="${serviceKey}"]`);
      if (!item) return;
      item.dataset.status = status; // 'healthy' | 'warning' | 'error'
      const descEl = item.querySelector('.health-item__desc');
      const badgeEl = item.querySelector('.health-badge');
      if (descEl && descText) descEl.textContent = descText;
      if (badgeEl && badgeText) badgeEl.textContent = badgeText;
    };

    if (health.server) {
      applyService('server', health.server.ok ? 'healthy' : 'error', health.server.detail || 'FastAPI / ASGI worker active', health.server.ok ? 'Online' : 'Offline');
    } else {
      applyService('server', 'healthy', 'Local HTTP & SSE telemetry active', 'Online');
    }

    if (health.telegram) {
      applyService('telegram', health.telegram.connected ? 'healthy' : 'error', health.telegram.detail || 'Saved Messages channel ready', health.telegram.connected ? 'Connected' : 'Disconnected');
    }

    if (health.icloud) {
      applyService('icloud', health.icloud.authenticated ? 'healthy' : 'warning', health.icloud.detail || 'Apple ID session valid', health.icloud.authenticated ? 'Authenticated' : 'Auth Needed');
    }

    if (health.gphotos) {
      applyService('gphotos', health.gphotos.authenticated ? 'healthy' : 'warning', health.gphotos.detail || 'Saved browser profile', health.gphotos.authenticated ? 'Connected' : 'Sign-In Needed');
    }

    if (health.scheduler) {
      applyService('scheduler', health.scheduler.running ? 'healthy' : 'warning', health.scheduler.detail || 'Automated polling active', health.scheduler.running ? 'Running' : 'Paused');
    }

    if (health.battery) {
      const pct = health.battery.percent ?? 100;
      const ac = health.battery.power_plugged ? 'AC Power' : 'Battery';
      applyService('battery', health.battery.low_battery_paused ? 'warning' : 'healthy', `${pct}% · ${ac}`, `${pct}%`);
    }

    if (health.network) {
      applyService('network', health.network.online !== false ? 'healthy' : 'error', health.network.detail || 'Upstream reachable', health.network.online !== false ? 'Reachable' : 'Offline');
    }

    if (health.staging) {
      const bytes = health.staging.bytes ?? 0;
      applyService('staging', bytes === 0 ? 'healthy' : 'warning', bytes === 0 ? 'Transient buffer clean' : 'Active transfer buffer', formatBytes(bytes));
    }

    if (health.watcher) {
      applyService(
        'watcher',
        health.watcher.running ? 'healthy' : 'warning',
        health.watcher.detail || (health.watcher.running ? 'kqueue kernel listener active' : 'Watcher idle'),
        health.watcher.running ? 'Active' : 'Idle'
      );
    }
  }

  /**
   * 12. SETTINGS MODAL & DIRTY-STATE MANAGEMENT
   */
  function openSettingsModal() {
    state.settingsReturnFocus = document.activeElement;
    authElement('advancedTelegramKeys').append(authElement('tgKeysSection'));
    authElement('telegramKeysDetails').open = false;
    authElement('systemDetails').open = false;
    authElement('settingsTab-general').click();
    state.settings.original = {};
    dom.saveSettingsBtn.disabled = true;
    dom.openSettingsBtn.setAttribute('aria-expanded', 'true');
    loadSettingsFromBackend();

    const nav = window.DayVaultMotion?.navigation;
    if (nav) {
      nav.open(dom.settingsModal, {
        backdrop: dom.settingsBackdrop,
        returnFocus: state.settingsReturnFocus,
        focus: dom.closeSettingsBtn,
      });
    } else {
      dom.settingsBackdrop.hidden = false;
      dom.settingsModal.hidden = false;
      dom.closeSettingsBtn.focus();
    }
  }

  function closeSettingsModal() {
    dom.openSettingsBtn.setAttribute('aria-expanded', 'false');
    clearTelegramKeyFields();

    const nav = window.DayVaultMotion?.navigation;
    if (nav?.isOpen(dom.settingsModal)) {
      nav.close(dom.settingsModal, { returnFocus: state.settingsReturnFocus });
      return;
    }
    dom.settingsBackdrop.hidden = true;
    dom.settingsModal.hidden = true;
    if (state.settingsReturnFocus) {
      state.settingsReturnFocus.focus();
    }
  }

  async function loadSettingsFromBackend() {
    try {
      const data = await apiJson(DAYVAULT_CONFIG.endpoints.settings);
      populateSettingsControls(data.settings, data.options);
      state.settings.original = collectSettingsDraft();
      markSettingsClean(state.sourcesInfo.demo ? 'Demo settings are read-only' : undefined);
    } catch (error) {
      dom.settingsDirtyStatus.textContent = error.message;
    }
  }

  function populateSettingsControls(data, options) {
    const schedule = authElement('setting-schedule');
    if (options) {
      for (const { value, label } of options.schedules) {
        if (![...schedule.options].some((option) => option.value === value)) {
          schedule.add(new Option(label, value));
        }
      }
    }
    const batteryThreshold = data.battery_threshold ?? state.profile?.battery_threshold;
    authElement('batteryThresholdHint').textContent = `Below ${batteryThreshold}% while on battery.`;
    dom.settingsForm.querySelectorAll('[data-setting-key]').forEach((control) => {
      const key = control.dataset.settingKey;
      control.disabled = Boolean(state.sourcesInfo.demo);
      const value = key === 'auto_sync_enabled'
        ? data.auto_sync_enabled && !data.automation_paused && data.schedule !== 'disabled'
        : data[key];
      if (control.getAttribute('role') === 'switch') {
        control.setAttribute('aria-checked', String(Boolean(value)));
      } else {
        control.value = value;
      }
    });
    renderSettingsUploadMode();
  }

  function renderSettingsUploadMode() {
    const usbSelected = authElement('setting-media_source').value === 'usb';
    const mode = authElement('setting-upload_mode');
    if (usbSelected) mode.value = 'preview';
    else if (mode.disabled && !state.sourcesInfo.demo) mode.value = state.profile?.upload_mode || 'preview';
    mode.disabled = Boolean(state.sourcesInfo.demo || usbSelected);
    authElement('usbPreviewHint').hidden = !usbSelected;
  }

  function collectSettingsDraft() {
    const draft = {};
    dom.settingsForm.querySelectorAll('[data-setting-key]').forEach((control) => {
      const key = control.dataset.settingKey;
      if (control.getAttribute('role') === 'switch') {
        draft[key] = control.getAttribute('aria-checked') === 'true';
      } else if (control.type === 'number') {
        draft[key] = Number(control.value);
      } else {
        draft[key] = control.value.trim();
      }
    });
    return draft;
  }

  function settingsPatch() {
    const draft = collectSettingsDraft();
    return Object.fromEntries(Object.entries(draft).filter(([key, value]) =>
      value !== state.settings.original[key] && !(key === 'upload_mode' && draft.media_source === 'usb')));
  }

  function checkSettingsDirty() {
    if (state.sourcesInfo.demo || !Object.keys(state.settings.original).length) return;
    if (Object.keys(settingsPatch()).length) {
      dom.settingsDirtyStatus.dataset.state = 'dirty';
      dom.settingsDirtyStatus.textContent = 'Unsaved changes';
      dom.saveSettingsBtn.disabled = false;
      dom.discardSettingsBtn.hidden = false;
    } else {
      markSettingsClean();
    }
  }

  function markSettingsClean(msg = 'All changes saved') {
    dom.settingsDirtyStatus.dataset.state = 'clean';
    dom.settingsDirtyStatus.textContent = msg;
    dom.saveSettingsBtn.disabled = true;
    dom.discardSettingsBtn.hidden = true;
  }

  /**
   * 13. SERVER-SENT EVENTS (SSE) REAL-TIME STREAM
   */
  let eventSource = null;
  let sseReconnectTimer = null;

  function connectSSE() {
    if (eventSource) {
      eventSource.close();
    }

    try {
      eventSource = new EventSource(DAYVAULT_CONFIG.endpoints.eventsStream);

      eventSource.onopen = () => {
        state.sseConnected = true;
        dom.connectionPill.dataset.status = 'connected';
        dom.connectionLabel.textContent = 'Live updates connected';
        refreshStatus();
      };

      eventSource.onmessage = (event) => {
        try {
          const payload = JSON.parse(event.data);
          handleRealtimePayload(payload);
        } catch {
          // Ignore malformed keepalive frames
        }
      };

      // Support named SSE events commonly emitted by Python backends
      ['sync_progress', 'file_complete', 'buffer_purged', 'session_complete', 'metrics', 'health', 'log', 'error'].forEach(
        (eventName) => {
          eventSource.addEventListener(eventName, (event) => {
            try {
              const payload = JSON.parse(event.data);
              handleRealtimePayload({ event_type: eventName, ...payload });
            } catch {
              // Ignore malformed frames
            }
          });
        }
      );

      eventSource.onerror = () => {
        state.sseConnected = false;
        dom.connectionPill.dataset.status = 'disconnected';
        dom.connectionLabel.textContent = 'Reconnecting…';
        eventSource.close();
        clearTimeout(sseReconnectTimer);
        sseReconnectTimer = setTimeout(connectSSE, 4000);
      };
    } catch {
      dom.connectionPill.dataset.status = 'disconnected';
      dom.connectionLabel.textContent = 'Stream Offline';
    }
  }

  function handleRealtimePayload(payload = {}) {
    const type = payload.event_type;
    if (type === 'sync_progress') updateSyncProgressUI(payload);
    if (type === 'buffer_purged') triggerCleanupConfirmation(payload.remaining_buffer_bytes ?? 0);
    if (type === 'file_complete' || type === 'session_complete' || type === 'sync_failed') {
      fetchLedger();
    }
    if (type?.startsWith('sync_') || type?.startsWith('scheduler_') || ['file_complete', 'session_complete'].includes(type)) {
      queueStatusRefresh();
    }
    if (type === 'settings_updated') {
      refreshProfile();
      fetchSourcesStatus();
      queueStatusRefresh();
    }
    if (type === 'sync_failed') {
      refreshStatus();
      fetchSourcesStatus();
    }

    if (['gphotos_auth_started', 'gphotos_auth_completed', 'gphotos_auth_failed'].includes(payload.event_type)) {
      checkGphotosAuthorization();
    }

    if (
      payload.event_type === 'telegram_auth_started' ||
      payload.event_type === 'telegram_auth_qr' ||
      payload.event_type === 'telegram_auth_needs_code' ||
      payload.event_type === 'telegram_auth_needs_password' ||
      payload.event_type === 'telegram_auth_completed' ||
      payload.event_type === 'telegram_auth_failed'
    ) {
      refreshAuthState(telegramAuth);
      if (payload.event_type === 'telegram_auth_completed') {
        fetchSourcesStatus();
        showToast({
          title: 'Telegram connected',
          message: payload.message || 'Saved Messages verified.',
          variant: 'success',
          duration: 4200,
        });
      }
    }

    if (
      payload.event_type === 'icloud_auth_started' ||
      payload.event_type === 'icloud_auth_needs_2fa' ||
      payload.event_type === 'icloud_auth_needs_2sa' ||
      payload.event_type === 'icloud_auth_completed' ||
      payload.event_type === 'icloud_auth_failed'
    ) {
      refreshAuthState(icloudAuth);
      if (payload.event_type === 'icloud_auth_completed') {
        fetchSourcesStatus();
        showToast({
          title: 'Apple iCloud connected',
          message: payload.message || 'Trusted session saved.',
          variant: 'success',
          duration: 4200,
        });
      }
    }

    if (payload.event_type === 'daemon_installed' || payload.event_type === 'daemon_uninstalled') {
      fetchSourcesStatus();
    }

    if (payload.message || payload.log) {
      appendActivityEvent({
        type: payload.level || payload.phase || 'info',
        tag: payload.tag || payload.phase || 'EVENT',
        message: payload.message || payload.log,
        timestamp: payload.timestamp,
        error_details: payload.error_details,
      });
    }
  }

  /**
   * 14. INITIAL HYDRATION & EVENT LISTENERS
   */
  let statusRequest = 0;
  let statusRefreshTimer;

  async function refreshStatus() {
    const revision = ++statusRequest;
    try {
      const data = await apiJson(DAYVAULT_CONFIG.endpoints.status);
      if (revision === statusRequest) applyStatus(data);
    } catch {
      if (revision === statusRequest) {
        state.status = {};
        renderHome();
      }
    }
  }

  function queueStatusRefresh() {
    if (statusRefreshTimer) return;
    statusRefreshTimer = setTimeout(() => {
      statusRefreshTimer = null;
      refreshStatus();
    }, 200);
  }

  async function refreshProfile() {
    try {
      const data = await apiJson(DAYVAULT_CONFIG.endpoints.settings);
      state.profile = data.settings;
      renderSourceChooser();
    } catch {
      // Retain the last saved preferences until the backend reconnects.
    }
  }

  async function hydrateInitialDashboard() {
    authElement('startupMessage').textContent = 'Loading DayVault…';
    authElement('retryStartupBtn').hidden = true;
    try {
      const [data, sources, status] = await Promise.all([
        apiJson(DAYVAULT_CONFIG.endpoints.settings),
        apiJson(DAYVAULT_CONFIG.endpoints.sourcesStatus),
        apiJson(DAYVAULT_CONFIG.endpoints.status),
      ]);
      state.profile = data.settings;
      state.sourcesInfo = sources;
      state.accountsOnline = true;
      applyStatus(status);
      observeGphotosAuthorization(sources);
      authElement('startupPanel').hidden = true;
      if (sources.demo || data.settings.onboarding_completed) showHome(false);
      else resumeSetup(false);
      connectSSE();
      fetchRecentEvents();
      refreshDiagnostics();
      fetchLedger();
      setInterval(() => {
        if (!state.status.ok || !state.sseConnected || activeBackupStates.has(state.systemState)) refreshStatus();
      }, 5000);
      setInterval(() => fetchSourcesStatus({ syncAuthState: true }), 30000);
      setInterval(() => {
        if (!document.hidden && state.sourcesInfo.media_source === 'usb') fetchSourcesStatus();
      }, 2000);
    } catch {
      authElement('startupMessage').textContent = 'Could not load DayVault. Check that it is running and try again.';
      authElement('retryStartupBtn').hidden = false;
    }
  }

  function refreshDiagnostics() {
    apiJson(DAYVAULT_CONFIG.endpoints.health).then(updateHealthUI).catch(() => {});
  }

  let gphotosAuthPollTimer = null;
  let gphotosAuthStartTime = 0;
  let gphotosAuthLaunching = false;
  let gphotosAuthPollRequest = null;
  let gphotosAuthError = '';

  function stopGphotosAuthPolling() {
    clearInterval(gphotosAuthPollTimer);
    gphotosAuthPollTimer = null;
  }

  function observeGphotosAuthorization(info) {
    if (gphotosAuthLaunching) return;
    if (info.gphotos_auth_in_progress) {
      if (state.gphotosAuthInProgress) return;
      state.gphotosAuthInProgress = true;
      gphotosAuthStartTime = Date.now();
      gphotosAuthError = '';
      ensureGphotosAuthPolling();
      return;
    }

    const completed = info.gphotos_auth_last_result === 'completed';
    const failed = info.gphotos_auth_last_result === 'failed';
    if (state.gphotosAuthInProgress) {
      finishGphotosAuthorization(
        completed || (!failed && Boolean(info.gphotos_authenticated)),
        info.gphotos_auth_last_message || 'Google Photos sign-in did not complete.'
      );
    } else if (completed || failed) {
      gphotosAuthError = failed ? info.gphotos_auth_last_message || 'Google Photos sign-in did not complete.' : '';
    }
  }

  function checkGphotosAuthorization() {
    if (gphotosAuthLaunching || gphotosAuthPollRequest) return;
    gphotosAuthPollRequest = fetchSourcesStatus({ syncAuthState: true }).finally(() => {
      gphotosAuthPollRequest = null;
    });
  }

  function ensureGphotosAuthPolling() {
    if (gphotosAuthPollTimer) return;
    gphotosAuthPollTimer = setInterval(() => {
      if (Date.now() - gphotosAuthStartTime >= 360000) {
        finishGphotosAuthorization(false, 'DayVault could not confirm sign-in. Check the Chrome window and try again.');
        return;
      }
      renderGphotosAuthStatus();
      checkGphotosAuthorization();
    }, 1500);
  }

  function renderGphotosAuthStatus() {
    const busy = state.gphotosAuthInProgress;
    document.getElementById('gphotosAuthStatus').hidden = !busy && !gphotosAuthError;
    document.getElementById('gphotosAuthSpinner').hidden = !busy;
    document.getElementById('gphotosAuthHelp').hidden = !busy || Date.now() - gphotosAuthStartTime < 15000;
    const message = busy
      ? (gphotosAuthLaunching
        ? 'Opening Chrome for Google Photos sign-in…'
        : 'A Chrome window just opened. Sign in to your Google account there.')
      : gphotosAuthError;
    const label = document.getElementById('gphotosAuthMessage');
    if (label.textContent !== message) label.textContent = message;
  }

  function finishGphotosAuthorization(success, message) {
    state.gphotosAuthInProgress = false;
    gphotosAuthError = success ? '' : message;
    stopGphotosAuthPolling();
    renderSourceChooser();
    fetch(DAYVAULT_CONFIG.endpoints.health)
      .then((res) => (res.ok ? res.json() : null))
      .then((health) => {
        if (health) updateHealthUI(health);
      })
      .catch(() => {});
    showToast({
      title: success ? 'Google Photos connected' : 'Google Photos sign-in failed',
      message,
      variant: success ? 'success' : 'error',
      duration: success ? 4200 : 6000,
    });
  }

  async function startGphotosAuthorization() {
    if (state.gphotosAuthInProgress) return;
    state.gphotosAuthInProgress = true;
    gphotosAuthLaunching = true;
    gphotosAuthError = '';
    gphotosAuthStartTime = Date.now();
    renderSourceChooser();
    try {
      await apiJson(DAYVAULT_CONFIG.endpoints.gphotosConnect, 'POST');
      gphotosAuthLaunching = false;
      renderGphotosAuthStatus();
      ensureGphotosAuthPolling();
      checkGphotosAuthorization();
    } catch (err) {
      gphotosAuthLaunching = false;
      finishGphotosAuthorization(false, err.message);
    }
  }

  let sourcesStatusRevision = 0;

  async function fetchSourcesStatus({ syncAuthState = false } = {}) {
    const revision = ++sourcesStatusRevision;
    try {
      const res = await fetch(DAYVAULT_CONFIG.endpoints.sourcesStatus);
      if (!res.ok) throw new Error('Account status is unavailable.');
      const info = await res.json();
      if (revision !== sourcesStatusRevision) return null;
      state.sourcesInfo = info;
      state.accountsOnline = true;
      if (syncAuthState) observeGphotosAuthorization(info);
      renderSourceChooser(info);
      return info;
    } catch {
      if (revision === sourcesStatusRevision) {
        state.accountsOnline = false;
        renderHome();
      }
      return null;
    }
  }

  const providers = {
    icloud: { name: 'iCloud Photos', flag: 'icloud_authenticated', button: 'connectIcloudBtn' },
    gphotos: { name: 'Google Photos', flag: 'gphotos_authenticated', button: 'connectGphotosBtn' },
    telegram: { name: 'Telegram', flag: 'telegram_connected', button: 'connectTelegramBtn' },
  };
  let openTelegram;
  let completingSetup = false;
  let setupSaveFailed = false;

  function usbSetupReady(info) {
    return !info.usb_checking && !info.usb_setup_error;
  }

  function usbConnectionMessage(info) {
    if (info.usb_checking) return 'Checking USB setup…';
    if (info.usb_setup_error) return info.usb_setup_error;
    if (!info.usb_connected) return 'Connect your iPhone or camera via USB.';
    return (info.usb_device || 'USB device') + ' connected. Unlock your iPhone and tap Trust if prompted.';
  }

  function hasPhotoSource(info) {
    return info.media_source === 'usb'
      ? usbSetupReady(info)
      : Boolean(info.icloud_authenticated || info.gphotos_authenticated);
  }

  function missingAccounts(info, selected = info.media_source) {
    const required = selected === 'both' ? ['icloud', 'gphotos'] : selected === 'usb' ? [] : [selected || 'icloud'];
    return [...required, 'telegram'].filter((key) => !info[providers[key].flag]);
  }

  function backupReady(info, selected) {
    return state.accountsOnline && !info.demo
      && missingAccounts(info, selected).length === 0
      && ((selected || info.media_source) !== 'usb' || usbSetupReady(info));
  }

  function renderSourceChooser(info = state.sourcesInfo) {
    const name = state.profile?.display_name;
    authElement('homeGreeting').textContent = name ? `Hi, ${name}` : '';
    authElement('setupPhotosHeading').textContent = `Hi ${name || 'there'}, where are your photos?`;
    authElement('setupToTelegramBtn').disabled = !hasPhotoSource(info);
    const usbSelected = info.media_source === 'usb';
    const selectUsb = authElement('selectUsbBtn');
    selectUsb.disabled = Boolean(info.demo || usbSelected);
    selectUsb.textContent = usbSelected ? 'USB Plug-In selected' : 'Use USB Plug-In';
    authElement('usbAccountStatus').textContent = usbSelected
      ? usbConnectionMessage(info) : 'Back up an iPhone or camera as Telegram previews.';
    for (const [key, provider] of Object.entries(providers)) {
      const connected = Boolean(info[provider.flag]);
      const status = authElement(`${key}AccountStatus`);
      status.textContent = connected
        ? (key === 'telegram' && info.telegram_account ? `Connected · ${info.telegram_account}` : 'Connected')
        : 'Not connected';
      status.dataset.connected = String(connected);

      const button = authElement(provider.button);
      button.disabled = Boolean(info.demo || (key === 'gphotos' && state.gphotosAuthInProgress));
      button.textContent = key === 'gphotos' && state.gphotosAuthInProgress ? 'Waiting for Google sign-in…'
        : key === 'gphotos' && gphotosAuthError ? 'Retry Google Photos'
        : `${connected ? 'Reconnect' : 'Connect'} ${key === 'icloud' ? 'iCloud' : provider.name}`;
    }
    const includeOlder = authElement('includeOlderGphotos');
    includeOlder.checked = Boolean(state.profile?.gphotos_include_older);
    includeOlder.disabled = !state.profile || state.gphotosScopePending || Boolean(info.demo);
    authElement('gphotosBackupScope').hidden = !info.gphotos_authenticated || Boolean(info.demo);
    const cutoff = info.gphotos_sync_after ? formatDateTime(info.gphotos_sync_after) : '';
    authElement('gphotosBackupScopeHint').textContent = includeOlder.checked
      ? 'Backups can include photos and videos already in your Google Photos library.'
      : cutoff ? `Backups only include Google Photos taken on or after ${cutoff}.`
      : 'Backups only include Google Photos taken after you connect.';
    authElement('toggleDaemonBtn').setAttribute('aria-checked', String(Boolean(info.daemon_installed)));
    authElement('toggleDaemonBtn').disabled = Boolean(info.demo);
    authElement('rerunSetupBtn').disabled = Boolean(info.demo);
    authElement('testNotificationBtn').disabled = Boolean(info.demo);
    if (info.demo) authElement('saveTgKeysBtn').disabled = true;
    renderGphotosAuthStatus();
    renderHome();
    if (state.step === 'Telegram' && info.telegram_connected && hasPhotoSource(info) && !setupSaveFailed) {
      finishSetup();
    }
  }

  function renderHome() {
    const info = state.sourcesInfo;
    const sync = state.status.sync || {};
    const active = activeBackupStates.has(state.systemState);
    const ready = backupReady(info);
    const usbSelected = info.media_source === 'usb';
    const schedule = state.profile?.schedule;
    const enabled = Boolean(state.profile?.auto_sync_enabled && !state.profile.automation_paused && schedule !== 'disabled');
    const missing = missingAccounts(info);
    const lastResult = sync.last_status || state.status.last_session?.status;
    const completedWithErrors = lastResult === 'completed_with_errors';
    const failed = ['failed', 'skipped'].includes(lastResult) || completedWithErrors || state.systemState === 'failed';
    const setupPending = state.profile && !state.profile.onboarding_completed && !info.demo;
    let title = 'Ready to back up your photos';
    let message = 'Your photos and videos are saved to your Telegram Saved Messages.';
    let action = 'Back Up Now';

    if (active) {
      const activeStates = {
        preparing: ['Preparing your backup…', 'DayVault is checking your connected accounts.', 'Please wait'],
        running: ['Backing up your photos…', 'You can pause or stop at any time.', 'Pause'],
        pausing: ['Pausing your backup…', 'DayVault will finish the current item first.', 'Pausing…'],
        paused: ['Your backup is paused', sync.pause_reason === 'manual' ? 'Continue whenever you’re ready.'
          : 'Check your power or network connection before continuing.', 'Resume'],
        cancelling: ['Stopping your backup…', 'DayVault is clearing temporary files.', 'Stopping…'],
      };
      [title, message, action] = activeStates[state.systemState];
    } else if (info.demo) {
      title = 'Explore DayVault';
      message = 'Open Gallery to browse sample photos and videos.';
    } else if (!state.status.ok || !state.accountsOnline) {
      title = 'Checking your backup connection';
      message = 'DayVault will check again when the connection returns.';
    } else if (usbSelected && (!usbSetupReady(info) || !info.usb_connected || sync.auth_required === 'usb')) {
      title = info.usb_setup_error ? 'USB setup needs attention' : 'Waiting for your USB device';
      message = usbConnectionMessage(info);
    } else if (!ready) {
      const names = missing.map((key) => providers[key].name).join(' and ');
      title = setupPending ? 'Finish setting up your backup' : 'An account needs your attention';
      message = `Connect ${names} to back up your photos.`;
    } else if (failed) {
      title = completedWithErrors ? 'Some items still need a backup' : 'Your backup didn’t finish';
      message = lastResult === 'skipped'
        ? 'Check your Mac’s power, network, and available space, then try again.'
        : 'Try again to pick up the items that still need a backup.';
      action = 'Try Again';
    } else if (state.systemState === 'completed' && lastResult === 'completed') {
      if (sync.items_uploaded === 0) {
        title = 'No items backed up';
        message = 'The last run did not upload any items.';
        if (['gphotos', 'both'].includes(info.media_source) && !state.profile?.gphotos_include_older) {
          message = enabled
            ? 'Turn on Include existing Google Photos in the Google Photos card to queue an automatic backup.'
            : 'To back up older items, turn on Include existing Google Photos in the Google Photos card, then select Back Up Now.';
        }
      } else {
        title = 'Your backup is up to date';
        message = 'The last backup finished successfully.';
      }
    } else if (state.systemState === 'cancelled') {
      message = 'Your last backup stopped. You can start again whenever you’re ready.';
    }

    authElement('heroHeading').textContent = title;
    authElement('heroSubtitle').textContent = message;
    dom.syncNowLabel.textContent = action;
    const actionable = state.systemState === 'running' || (
      ready && (!usbSelected || info.usb_connected) && (!active || state.systemState === 'paused')
    );
    dom.syncNowBtn.disabled = state.syncActionPending || !state.status.ok || !actionable;
    authElement('cleanupStagingBtn').disabled = active || Boolean(info.demo);
    dom.cancelSyncBtn.hidden = !active;
    dom.cancelSyncBtn.disabled = state.syncActionPending || state.systemState === 'cancelling';
    authElement('resumeSetupBtn').hidden = !setupPending || active;
    const reconnect = authElement('reconnectBtn');
    reconnect.hidden = active || setupPending || !missing.length || info.demo || !state.accountsOnline;
    reconnect.textContent = missing.length ? `Connect ${providers[missing[0]].name}` : 'Reconnect account';

    const toggle = authElement('homeAutoSwitch');
    toggle.setAttribute('aria-checked', String(enabled));
    toggle.disabled = state.autoActionPending || !state.profile || info.demo || (!enabled && !ready);
    authElement('homeAutoState').textContent = enabled ? 'On' : 'Off';
    const scheduler = state.status.scheduler;
    const autoStatus = authElement('autoBackupStatus');
    autoStatus.hidden = !enabled || !ready || active || !scheduler;
    if (!autoStatus.hidden) {
      if (usbSelected && !info.usb_connected) {
        autoStatus.textContent = 'Auto-Backup starts when you connect a USB device.';
      } else if (scheduler.last_action === 'usb_retry_wait') {
        autoStatus.textContent = 'Auto-Backup will retry USB access.';
      } else if (scheduler.last_action === 'environment_blocked') {
        autoStatus.textContent = `Auto-Backup will retry. ${scheduler.last_skip_reason || ''}`;
      } else if (scheduler.next_run_at) {
        autoStatus.textContent = `Next automatic check: ${formatDateTime(scheduler.next_run_at)}`;
      } else {
        autoStatus.textContent = scheduler.running ? 'Auto-Backup is preparing its next check.' : 'Auto-Backup scheduler is stopped.';
      }
    }

    const progress = authElement('homeProgressBar');
    const total = sync.items_pending || 0;
    const processed = sync.items_processed || 0;
    authElement('homeProgress').hidden = !active;
    if (total) progress.value = Math.min(100, processed / total * 100);
    else progress.removeAttribute('value');
    authElement('homeProgressCount').textContent = total ? `${processed} of ${total} items` : '';
    authElement('homeProgressFile').textContent = state.status.sync_progress?.filename || sync.current_item?.filename || '';
  }

  function showHome(focus = true) {
    state.step = null;
    setupSaveFailed = false;
    authElement('mainContent').hidden = false;
    authElement('onboardingView').hidden = true;
    authElement('consumerHome').hidden = false;
    authElement('galleryView').hidden = true;
    dom.header.hidden = false;
    document.querySelector('[data-view-target="dashboard"]').click();
    const accounts = authElement('accountPanel');
    authElement('homeAccounts').append(accounts);
    accounts.querySelector('.account-grid').append(authElement('telegramAccountCard'));
    authElement('telegramAccountCard').hidden = false;
    accounts.append(authElement('telegramAuthDrawer'));
    authElement('accountsHeading').hidden = false;
    authElement('closeTelegramDrawerBtn').hidden = false;
    authElement('telegramAuthDrawer').hidden = true;
    authElement('icloudAuthDrawer').hidden = true;
    authElement('icPasswordInput').value = '';
    authElement('tgPasswordInput').value = '';
    clearTelegramKeyFields();
    authElement('advancedTelegramKeys').append(authElement('tgKeysSection'));
    renderSourceChooser();
    if (focus) authElement('heroHeading').focus();
  }

  function showSetupStep(step, focus = true) {
    state.step = step;
    setupSaveFailed = false;
    authElement('mainContent').hidden = false;
    authElement('galleryView').hidden = true;
    dom.header.hidden = true;
    authElement('consumerHome').hidden = true;
    authElement('onboardingView').hidden = false;
    for (const item of ['Name', 'Photos', 'Telegram']) {
      authElement(`setup${item}Step`).hidden = item !== step;
    }
    const stepIndex = ['Name', 'Photos', 'Telegram'].indexOf(step) + 1;
    authElement('setupProgress').textContent = `Step ${stepIndex} of 3`;
    setDrawerFeedback(authElement('setupFeedback'), '');
    authElement('finishSetupBtn').hidden = true;
    authElement('telegramAuthDrawer').hidden = true;
    authElement('icloudAuthDrawer').hidden = true;
    authElement('icPasswordInput').value = '';
    authElement('tgPasswordInput').value = '';
    clearTelegramKeyFields();

    if (step === 'Name') {
      const input = authElement('setupNameInput');
      input.value = state.profile.display_name || '';
      if (focus) input.focus();
    } else if (step === 'Photos') {
      const accounts = authElement('accountPanel');
      authElement('setupPhotosAccounts').append(accounts);
      authElement('accountsHeading').hidden = true;
      authElement('telegramAccountCard').hidden = true;
      if (focus) authElement('setupPhotosHeading').focus();
    } else {
      authElement('setupTelegramAccount').append(authElement('telegramAuthDrawer'));
      authElement('closeTelegramDrawerBtn').hidden = true;
      if (focus) authElement('setupTelegramHeading').focus();
      if (!state.sourcesInfo.telegram_connected) openTelegram();
    }
    renderSourceChooser();
  }

  function resumeSetup(focus = true) {
    showSetupStep(!state.profile.display_name ? 'Name'
      : hasPhotoSource(state.sourcesInfo) ? 'Telegram' : 'Photos', focus);
  }

  async function finishSetup() {
    if (completingSetup || !state.accountsOnline || !state.profile.display_name) return;
    completingSetup = true;
    setupSaveFailed = false;
    authElement('finishSetupBtn').hidden = true;
    try {
      if (!state.profile.onboarding_completed) {
        const result = await apiJson(DAYVAULT_CONFIG.endpoints.settings, 'PATCH', { onboarding_completed: true });
        state.profile = result.settings;
        await fetchSourcesStatus();
      }
      if (state.step === 'Telegram') {
        showHome();
        showToast({ title: `All set, ${state.profile.display_name}!`, variant: 'success' });
      }
    } catch (error) {
      if (state.step === 'Telegram') {
        setupSaveFailed = true;
        setDrawerFeedback(authElement('setupFeedback'), error.message, 'error');
        authElement('finishSetupBtn').hidden = false;
      }
    } finally {
      completingSetup = false;
    }
  }

  async function runSyncControl(path) {
    if (state.syncActionPending) return;
    state.syncActionPending = true;
    renderHome();
    try {
      await apiJson(path, 'POST');
    } catch (error) {
      showToast({ title: 'Could not update backup', message: error.message, variant: 'error' });
    } finally {
      await refreshStatus();
      state.syncActionPending = false;
      renderHome();
    }
  }

  function bindConsumerControls() {
    const endpoints = DAYVAULT_CONFIG.endpoints;
    authElement('retryStartupBtn').addEventListener('click', hydrateInitialDashboard);
    authElement('setupNameForm').addEventListener('submit', async (event) => {
      event.preventDefault();
      const input = authElement('setupNameInput');
      const display_name = input.value.trim();
      if (!display_name) {
        setDrawerFeedback(authElement('setupFeedback'), 'Enter a name to continue.', 'error');
        input.focus();
        return;
      }
      const save = authElement('saveSetupNameBtn');
      save.disabled = true;
      try {
        const data = await apiJson(endpoints.settings, 'PATCH', { display_name });
        state.profile = data.settings;
        showSetupStep('Photos');
      } catch (error) {
        setDrawerFeedback(authElement('setupFeedback'), error.message, 'error');
      } finally {
        save.disabled = false;
      }
    });

    authElement('selectUsbBtn').addEventListener('click', async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        const result = await apiJson(endpoints.settings, 'PATCH', { media_source: 'usb' });
        state.profile = result.settings;
        await fetchSourcesStatus();
      } catch (error) {
        showToast({ title: 'Could not select USB Plug-In', message: error.message, variant: 'error' });
      } finally {
        renderSourceChooser();
      }
    });
    authElement('setupToTelegramBtn').addEventListener('click', () => showSetupStep('Telegram'));
    authElement('setupBackBtn').addEventListener('click', () => showSetupStep('Photos'));
    authElement('finishSetupBtn').addEventListener('click', finishSetup);
    document.querySelectorAll('[data-skip-setup]').forEach((button) => button.addEventListener('click', () => showHome()));
    authElement('resumeSetupBtn').addEventListener('click', () => resumeSetup());
    authElement('rerunSetupBtn').addEventListener('click', () => {
      state.settingsReturnFocus = state.profile.display_name ? authElement('setupPhotosHeading') : authElement('setupNameInput');
      closeSettingsModal();
      showSetupStep(state.profile.display_name ? 'Photos' : 'Name');
    });
    authElement('reconnectBtn').addEventListener('click', () => {
      const provider = providers[missingAccounts(state.sourcesInfo)[0]];
      if (!provider) return;
      const button = authElement(provider.button);
      button.focus();
      button.click();
    });

    dom.syncNowBtn.addEventListener('click', () => {
      const path = state.systemState === 'running' ? endpoints.syncPause
        : state.systemState === 'paused' ? endpoints.syncResume : endpoints.syncStart;
      runSyncControl(path);
    });
    dom.cancelSyncBtn.addEventListener('click', () => runSyncControl(endpoints.syncCancel));
    authElement('includeOlderGphotos').addEventListener('change', async (event) => {
      const includeOlder = event.currentTarget;
      const requested = includeOlder.checked;
      state.gphotosScopePending = true;
      includeOlder.disabled = true;
      try {
        const updated = await apiJson(endpoints.settings, 'PATCH', { gphotos_include_older: requested });
        state.profile = updated.settings;
      } catch (error) {
        showToast({ title: 'Could not update Google Photos backup settings', message: error.message, variant: 'error' });
      } finally {
        state.gphotosScopePending = false;
        renderSourceChooser();
      }
    });
    authElement('homeAutoSwitch').addEventListener('click', async (event) => {
      const enabled = event.currentTarget.getAttribute('aria-checked') === 'true';
      state.autoActionPending = true;
      renderHome();
      try {
        const updated = !enabled && state.profile.schedule === 'disabled'
          ? await apiJson(endpoints.settings, 'PATCH', { auto_sync_enabled: true, schedule: 'realtime' })
          : await apiJson(endpoints.autoSync, 'POST', { mode: enabled ? 'disabled' : 'enabled' });
        state.profile = updated.settings;
      } catch (error) {
        showToast({ title: 'Could not update Auto-Backup', message: error.message, variant: 'error' });
      } finally {
        state.autoActionPending = false;
        renderHome();
        queueStatusRefresh();
      }
    });

    const diagnosticActions = [
      ['testNotificationBtn', '/api/notifications/test', 'Test notification sent'],
      ['cleanupStagingBtn', '/api/staging/cleanup', 'Temporary files cleaned'],
    ];
    for (const [id, path, title] of diagnosticActions) {
      const button = authElement(id);
      button.addEventListener('click', async () => {
        button.disabled = true;
        try {
          await apiJson(path, 'POST');
          showToast({ title, variant: 'success' });
          refreshStatus();
        } catch (error) {
          showToast({ title: 'Could not complete the action', message: error.message, variant: 'error' });
        } finally {
          button.disabled = false;
        }
      });
    }
    authElement('systemDetails').addEventListener('toggle', (event) => {
      if (event.target.open) refreshDiagnostics();
    });
    window.addEventListener('focus', () => {
      if (!state.profile) return;
      fetchSourcesStatus({ syncAuthState: true });
      refreshStatus();
    });
  }

  function bindEventListeners() {
    // Sticky header elevation on scroll (motion-scroll owns this when present)
    if (!window.DayVaultMotion?.scroll?.ownsHeaderScroll) {
      window.addEventListener(
        'scroll',
        () => {
          dom.header.classList.toggle('is-scrolled', window.scrollY > 8);
        },
        { passive: true }
      );
    }

    bindConsumerControls();

    // Activity Feed Controls
    dom.toggleAutoScrollBtn.addEventListener('click', () => {
      state.autoScrollActivity = !state.autoScrollActivity;
      dom.toggleAutoScrollBtn.setAttribute('aria-pressed', String(state.autoScrollActivity));
      dom.autoScrollDot.classList.toggle('is-on', state.autoScrollActivity);
    });

    dom.clearActivityBtn.addEventListener('click', () => {
      dom.activityTimeline.innerHTML = '';
      state.activityCount = 0;
      dom.activityEventCount.textContent = '0 events';
      dom.activityEmptyState.hidden = false;
    });

    dom.collapseActivityBtn.addEventListener('click', () => {
      const collapsed = dom.activityPanel.classList.toggle('is-collapsed');
      dom.collapseActivityBtn.setAttribute('aria-expanded', String(!collapsed));
    });

    // Ledger Search & Segmented Filters
    let searchDebounce = null;
    dom.ledgerSearchInput.addEventListener('input', () => {
      const val = dom.ledgerSearchInput.value.trim();
      dom.ledgerSearchClearBtn.hidden = val.length === 0;
      clearTimeout(searchDebounce);
      searchDebounce = setTimeout(() => {
        state.ledger.query = val;
        state.ledger.page = 1;
        fetchLedger();
      }, 220);
    });

    dom.ledgerSearchClearBtn.addEventListener('click', () => {
      dom.ledgerSearchInput.value = '';
      dom.ledgerSearchClearBtn.hidden = true;
      state.ledger.query = '';
      state.ledger.page = 1;
      fetchLedger();
      dom.ledgerSearchInput.focus();
    });

    dom.ledgerResetFiltersBtn.addEventListener('click', () => dom.ledgerSearchClearBtn.click());

    dom.ledgerPrevBtn.addEventListener('click', () => {
      if (state.ledger.page > 1) {
        state.ledger.page -= 1;
        fetchLedger();
      }
    });

    dom.ledgerNextBtn.addEventListener('click', () => {
      if (state.ledger.page < state.ledger.totalPages) {
        state.ledger.page += 1;
        fetchLedger();
      }
    });

    // Detail Drawer
    dom.closeRecordDrawerBtn.addEventListener('click', closeRecordDrawer);
    dom.recordDrawerBackdrop.addEventListener('click', closeRecordDrawer);
    dom.detailCopyHashBtn.addEventListener('click', () =>
      handleCopyInteraction(dom.detailCopyHashBtn, dom.detailCopyHashBtn.dataset.copyValue, 'SHA-256 checksum')
    );
    dom.detailCopyMsgIdBtn.addEventListener('click', () =>
      handleCopyInteraction(dom.detailCopyMsgIdBtn, dom.detailCopyMsgIdBtn.dataset.copyValue, 'Telegram Message ID')
    );

    // Settings Modal Navigation & Switches
    dom.openSettingsBtn.addEventListener('click', openSettingsModal);
    dom.closeSettingsBtn.addEventListener('click', closeSettingsModal);
    dom.settingsBackdrop.addEventListener('click', closeSettingsModal);

    document.querySelectorAll('.settings-nav__item').forEach((tabBtn) => {
      tabBtn.addEventListener('click', () => {
        const target = tabBtn.dataset.settingsTab;
        const tabs = Array.from(document.querySelectorAll('.settings-nav__item'));
        const currentIndex = tabs.findIndex((b) => b.classList.contains('is-active'));
        const nextIndex = tabs.indexOf(tabBtn);
        const direction =
          currentIndex === -1 || nextIndex === currentIndex || nextIndex > currentIndex ? 1 : -1;

        tabs.forEach((b) => {
          const active = b === tabBtn;
          b.classList.toggle('is-active', active);
          b.setAttribute('aria-selected', String(active));
          b.tabIndex = active ? 0 : -1;
        });

        let activePane = null;
        document.querySelectorAll('.settings-pane').forEach((pane) => {
          const match = pane.dataset.pane === target;
          pane.hidden = !match;
          pane.classList.toggle('is-active', match);
          if (match) activePane = pane;
        });

        dom.settingsActiveTabTitle.textContent = tabBtn.lastElementChild.textContent.trim();
        window.DayVaultMotion?.navigation?.revealPane(activePane, direction);
      });
      tabBtn.addEventListener('keydown', (event) => {
        const tabs = [...document.querySelectorAll('.settings-nav__item')];
        const target = event.key === 'Home' ? tabs[0] : event.key === 'End' ? tabs.at(-1) : null;
        if (!target) return;
        event.preventDefault();
        target.click();
        target.focus();
      });
    });

    dom.settingsForm.querySelectorAll('.os-switch[data-setting-key]').forEach((switchBtn) => {
      switchBtn.addEventListener('click', () => {
        const current = switchBtn.getAttribute('aria-checked') === 'true';
        switchBtn.setAttribute('aria-checked', String(!current));
        if (!current && switchBtn.id === 'setting-auto_sync_enabled' && authElement('setting-schedule').value === 'disabled') {
          authElement('setting-schedule').value = 'realtime';
        }
        checkSettingsDirty();
      });
    });

    dom.settingsForm.addEventListener('input', (event) => {
      if (!event.target.matches('[data-setting-key]')) return;
      if (event.target.id === 'setting-media_source') renderSettingsUploadMode();
      if (event.target.id === 'setting-schedule' && event.target.value === 'disabled') {
        authElement('setting-auto_sync_enabled').setAttribute('aria-checked', 'false');
      }
      checkSettingsDirty();
    });

    dom.discardSettingsBtn.addEventListener('click', () => {
      populateSettingsControls(state.settings.original);
      markSettingsClean('Changes reverted');
    });

    dom.settingsForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (dom.saveSettingsBtn.disabled) return;
      const invalid = [...dom.settingsForm.elements].find((control) => control.willValidate && !control.validity.valid);
      if (invalid) {
        const pane = invalid.closest('[data-pane]');
        if (pane?.hidden) authElement(`settingsTab-${pane.dataset.pane}`).click();
        invalid.reportValidity();
        return;
      }
      const patch = settingsPatch();
      if (!Object.keys(patch).length) return;
      if (patch.auto_sync_enabled === true && !backupReady(state.sourcesInfo, patch.media_source)) {
        dom.settingsDirtyStatus.textContent = 'Connect your backup accounts before turning on Auto-Backup.';
        return;
      }

      dom.saveSettingsBtn.disabled = true;
      dom.saveSettingsBtnLabel.textContent = 'Saving…';
      try {
        const result = await apiJson(DAYVAULT_CONFIG.endpoints.settings, 'PATCH', patch);
        state.profile = result.settings;
        populateSettingsControls(result.settings, result.options);
        state.settings.original = collectSettingsDraft();
        markSettingsClean('Preferences saved');
        await fetchSourcesStatus();
        renderSourceChooser();
      } catch (error) {
        dom.saveSettingsBtn.disabled = false;
        dom.settingsDirtyStatus.textContent = error.message;
      } finally {
        dom.saveSettingsBtnLabel.textContent = 'Save Preferences';
      }
    });

    // Global Keyboard Shortcuts ('/' for search, 'Escape' for modals/drawers)
    document.addEventListener('keydown', (e) => {
      const galleryView = document.getElementById('galleryView');
      const galleryOpen = galleryView && !galleryView.hidden;
      if (e.key === '/' && !document.activeElement.matches('input, textarea, select, [contenteditable]') &&
          !galleryOpen && !authElement('consumerHome').hidden && dom.settingsModal.hidden && dom.recordDrawer.hidden) {
        e.preventDefault();
        dom.ledgerSearchInput.focus();
      } else if (e.key === 'Escape') {
        if (!dom.settingsModal.hidden) closeSettingsModal();
        if (!dom.recordDrawer.hidden) closeRecordDrawer();
      }
    });

    // Health Refresh Button
    dom.refreshHealthBtn.addEventListener('click', async () => {
      try {
        const res = await fetch(DAYVAULT_CONFIG.endpoints.health);
        if (res.ok) updateHealthUI(await res.json());
      } catch {
        showToast({ title: 'Health check unreachable', variant: 'warning' });
      }
    });

    authElement('connectGphotosBtn').addEventListener('click', startGphotosAuthorization);

    bindOnboardingAuthControls();
  }

  const telegramAuth = {
    snapshot: {},
    status: DAYVAULT_CONFIG.endpoints.tgStatus,
    drawer: 'telegramAuthDrawer',
    feedback: 'tgAuthFeedback',
    render: renderTelegramAuth,
    revision: 0,
  };
  const icloudAuth = {
    snapshot: {},
    status: DAYVAULT_CONFIG.endpoints.icStatus,
    drawer: 'icloudAuthDrawer',
    feedback: 'icAuthFeedback',
    render: renderIcloudAuth,
    revision: 0,
  };
  let telegramMode = null;

  function authElement(id) {
    return document.getElementById(id);
  }

  function setDrawerFeedback(el, message, variant = 'info') {
    if (el.textContent !== message) el.textContent = message;
    el.hidden = !message;
    el.dataset.variant = variant;
  }

  function clearTelegramKeyFields() {
    for (const id of ['tgApiIdInput', 'tgApiHashInput', 'tgKeysPasteInput']) authElement(id).value = '';
  }

  async function apiJson(url, method = 'GET', payload = null) {
    const opts = { method, headers: {} };
    if (payload !== null) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(payload);
    }
    const res = await fetch(url, opts);
    let data = {};
    try {
      data = await res.json();
    } catch {
      // Ignore non-JSON bodies.
    }
    if (!res.ok || data.ok === false) throw new Error(data.error || `Request failed (${res.status})`);
    return data;
  }

  function secondsUntil(timestamp) {
    return Math.max(0, Math.ceil(timestamp - Date.now() / 1000));
  }

  function renderTelegramAuth(snap, previous) {
    const st = snap.state || 'idle';
    const drawer = authElement(telegramAuth.drawer);
    const mode = telegramMode || snap.mode || 'qr';
    const active = snap.mode === mode;
    const phone = mode === 'phone';
    const completed = st === 'completed';
    const qrReady = !phone && active && st === 'qr_ready' && snap.qr_data_uri;
    const needsCode = phone && active && st === 'needs_code';
    const needsPassword = active && st === 'needs_password';

    authElement('tgLoginSection').hidden = !snap.has_keys || completed;
    const keysTarget = snap.has_keys === false && !drawer.hidden && dom.settingsModal.hidden
      ? authElement('tgRequiredKeys') : authElement('advancedTelegramKeys');
    const keys = authElement('tgKeysSection');
    if (keys.parentElement !== keysTarget) keysTarget.append(keys);
    authElement('saveTgKeysBtn').disabled = Boolean(state.sourcesInfo.demo || telegramAuth.busy);

    for (const [id, selected] of [['startTgQrBtn', !phone], ['showTgPhoneBtn', phone]]) {
      const button = authElement(id);
      button.setAttribute('aria-pressed', String(selected));
      button.classList.toggle('btn--primary', selected);
      button.classList.toggle('btn--ghost', !selected);
      button.disabled = Boolean(telegramAuth.busy);
    }

    authElement('tgQrBox').hidden = !qrReady;
    const image = authElement('tgQrImg');
    if (qrReady) {
      if (image.getAttribute('src') !== snap.qr_data_uri) image.src = snap.qr_data_uri;
      const seconds = secondsUntil(snap.qr_expires_at);
      authElement('tgQrStatusText').textContent = seconds ? `Refreshes in ${seconds}s` : 'Refreshing QR code…';
    } else {
      image.removeAttribute('src');
    }
    authElement('retryTgQrBtn').hidden = phone || !['idle', 'failed'].includes(st);
    authElement('retryTgQrBtn').disabled = Boolean(telegramAuth.busy);
    authElement('tgPhoneBox').hidden = !phone || needsCode || needsPassword;
    authElement('sendTgPhoneBtn').disabled = Boolean(telegramAuth.busy || (active && st === 'connecting'));

    const codeBox = authElement('tgCodeBox');
    const passwordBox = authElement('tgPasswordBox');
    const showCode = needsCode && codeBox.hidden;
    const showPassword = needsPassword && passwordBox.hidden;
    codeBox.hidden = !needsCode;
    passwordBox.hidden = !needsPassword;
    const codeInput = authElement('tgCodeInput');
    const codeLabel = snap.code_length ? `${snap.code_length}-digit Telegram code` : 'Telegram verification code';
    codeInput.placeholder = codeLabel;
    codeInput.setAttribute('aria-label', codeLabel);
    authElement('verifyTgCodeBtn').disabled = Boolean(telegramAuth.busy);
    authElement('verifyTgPasswordBtn').disabled = Boolean(telegramAuth.busy);
    if (!drawer.hidden && showCode) authElement('tgCodeInput').focus();
    if (!drawer.hidden && showPassword) authElement('tgPasswordInput').focus();
    if (!drawer.hidden && active && st === 'failed' && previous.state === 'needs_code') {
      authElement('sendTgPhoneBtn').focus();
    }
  }

  function renderIcloudAuth(snap, previous) {
    const st = snap.state || 'idle';
    const drawer = authElement(icloudAuth.drawer);
    const box2fa = authElement('ic2faBox');
    const box2sa = authElement('ic2saBox');
    const select = authElement('ic2saDeviceSelect');
    const show2fa = st === 'needs_2fa' && box2fa.hidden;
    const show2sa = st === 'needs_2sa' && box2sa.hidden;
    authElement('icCredsBox').hidden = ['needs_2fa', 'needs_2sa'].includes(st);
    box2fa.hidden = st !== 'needs_2fa';
    box2sa.hidden = st !== 'needs_2sa';
    if (st === 'needs_2sa') {
      const selected = select.value;
      const options = (snap.devices || [])
        .map((device) => new Option(device.name || 'Trusted device', device.index));
      select.replaceChildren(...options);
      if (options.some((option) => option.value === selected)) select.value = selected;
    }
    const seconds = secondsUntil(snap.retry_at || 0);
    const countdown = authElement('icRetryCountdown');
    countdown.hidden = !seconds;
    if (seconds) {
      const minutes = Math.floor(seconds / 60);
      countdown.textContent = `Try again in ${minutes}:${String(seconds % 60).padStart(2, '0')}.`;
    }

    const busy = Boolean(icloudAuth.busy);
    authElement('startIcAuthBtn').disabled = busy || st === 'connecting' || seconds > 0;
    authElement('verifyIc2faBtn').disabled = busy;
    authElement('sendIc2saBtn').disabled = busy || !select.options.length;
    authElement('verifyIc2saBtn').disabled = busy || !select.options.length;
    select.disabled = busy;
    if (snap.invalid_credentials && !previous.invalid_credentials) {
      const password = authElement('icPasswordInput');
      password.value = '';
      if (!drawer.hidden) password.focus();
    }
    if (!drawer.hidden && show2fa) authElement('ic2faInput').focus();
    if (!drawer.hidden && show2sa) select.focus();
  }

  function applyAuthSnapshot(auth, snap) {
    const previous = auth.snapshot;
    auth.snapshot = snap;
    auth.render(snap, previous);
    const message = snap.error || (snap.state === 'qr_ready' ? '' : snap.message) || '';
    setDrawerFeedback(
      authElement(auth.feedback),
      message,
      snap.error ? 'error' : snap.state === 'completed' ? 'success' : 'info'
    );
    if (snap.state === 'completed' && previous.state !== 'completed') fetchSourcesStatus();

    if (['connecting', 'qr_ready'].includes(snap.state) || secondsUntil(snap.retry_at || 0)) {
      if (!auth.timer) {
        auth.timer = setInterval(() => {
          if (auth.snapshot.retry_at) applyAuthSnapshot(auth, auth.snapshot);
          else if (!auth.busy && !auth.refreshing) refreshAuthState(auth);
        }, 1000);
      }
    } else {
      clearInterval(auth.timer);
      auth.timer = null;
    }
  }

  async function refreshAuthState(auth) {
    if (auth.busy) return null;
    const revision = ++auth.revision;
    auth.refreshing = true;
    try {
      const snap = await apiJson(auth.status);
      if (revision !== auth.revision) return null;
      applyAuthSnapshot(auth, snap);
      return snap;
    } catch {
      return null;
    } finally {
      if (revision === auth.revision) auth.refreshing = false;
    }
  }

  async function runAuthAction(auth, request, pendingMessage) {
    if (auth.busy) return null;
    auth.revision++;
    auth.refreshing = false;
    auth.busy = true;
    auth.render(auth.snapshot, auth.snapshot);
    if (pendingMessage) setDrawerFeedback(authElement(auth.feedback), pendingMessage);
    try {
      const snap = await request();
      auth.busy = false;
      applyAuthSnapshot(auth, snap);
      return snap;
    } catch (err) {
      auth.busy = false;
      auth.render(auth.snapshot, auth.snapshot);
      setDrawerFeedback(authElement(auth.feedback), err.message, 'error');
      return null;
    }
  }

  function bindAuthForm(formId, auth, endpoint, payload, { codeId, digits, pending, restoreFocus } = {}) {
    const form = authElement(formId);
    const codeInput = codeId && authElement(codeId);
    const codeLength = () => typeof digits === 'function' ? digits() : digits;
    const button = form.querySelector('button[type="submit"]');
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (auth.busy || button.disabled) return;
      const length = codeLength();
      if (digits && (!codeInput.value || (length && codeInput.value.length !== length))) {
        const hint = length ? `Enter the ${length}-digit verification code.` : 'Enter the verification code.';
        setDrawerFeedback(authElement(auth.feedback), hint, 'error');
        codeInput.focus();
        return;
      }
      const body = payload();
      if (codeInput) codeInput.value = '';
      const snap = await runAuthAction(auth, () => apiJson(endpoint, 'POST', body), pending);
      const input = codeInput || (restoreFocus && authElement(restoreFocus));
      if (input && (!snap || snap.error) && input.getClientRects().length) input.focus();
    });
    if (digits) {
      codeInput.addEventListener('input', () => {
        codeInput.value = codeInput.value.replace(/\D/g, '');
        const length = codeLength();
        if (length && codeInput.value.length === length && !button.disabled) form.requestSubmit(button);
      });
    }
  }

  function bindOnboardingAuthControls() {
    const endpoints = DAYVAULT_CONFIG.endpoints;
    const tgDrawer = authElement(telegramAuth.drawer);
    const icDrawer = authElement(icloudAuth.drawer);
    const value = (id) => authElement(id).value;
    const startQr = () => runAuthAction(
      telegramAuth,
      () => apiJson(endpoints.tgQr, 'POST', { send_ping: true }),
      'Generating Telegram QR code…'
    );
    const closeDrawer = (drawer, connectId) => {
      drawer.hidden = true;
      authElement(connectId).focus();
    };

    openTelegram = async () => {
      icDrawer.hidden = true;
      tgDrawer.hidden = false;
      telegramMode = null;
      const retry = authElement('retryTelegramStatusBtn');
      retry.hidden = true;
      const snap = await refreshAuthState(telegramAuth);
      if (tgDrawer.hidden || telegramAuth.busy) return;
      if (!snap) {
        setDrawerFeedback(authElement(telegramAuth.feedback), 'Could not load Telegram sign-in.', 'error');
        retry.hidden = false;
      } else if (snap.has_keys && ['idle', 'failed', 'completed'].includes(snap.state)) {
        telegramMode = 'qr';
        await startQr();
      } else if (snap.state === 'needs_code') {
        authElement('tgCodeInput').focus();
      } else if (snap.state === 'needs_password') {
        authElement('tgPasswordInput').focus();
      }
    };
    authElement('retryTelegramStatusBtn').addEventListener('click', openTelegram);
    authElement('connectTelegramBtn').addEventListener('click', () => {
      if (tgDrawer.hidden) openTelegram();
      else authElement('closeTelegramDrawerBtn').click();
    });
    authElement('closeTelegramDrawerBtn').addEventListener('click', () => {
      closeDrawer(tgDrawer, 'connectTelegramBtn');
      clearTelegramKeyFields();
      authElement('advancedTelegramKeys').append(authElement('tgKeysSection'));
    });
    authElement('startTgQrBtn').addEventListener('click', () => {
      const snap = telegramAuth.snapshot;
      if ((telegramMode || snap.mode) === 'qr' && ['connecting', 'qr_ready', 'needs_password'].includes(snap.state)) return;
      telegramMode = 'qr';
      startQr();
    });
    authElement('retryTgQrBtn').addEventListener('click', startQr);
    authElement('showTgPhoneBtn').addEventListener('click', async () => {
      const snap = telegramAuth.snapshot;
      if ((telegramMode || snap.mode) === 'phone') return;
      telegramMode = 'phone';
      if (snap.mode === 'qr' && ['connecting', 'qr_ready', 'needs_password', 'failed'].includes(snap.state)) {
        const cancelled = await runAuthAction(telegramAuth, () => apiJson(endpoints.tgCancel, 'POST', {}));
        if (!cancelled) {
          telegramMode = 'qr';
          telegramAuth.render(snap, snap);
          return;
        }
      } else {
        telegramAuth.render(snap, snap);
      }
      if (!tgDrawer.hidden) authElement('tgPhoneInput').focus();
    });
    authElement('tgKeysPasteInput').addEventListener('input', (event) => {
      const text = event.target.value;
      const hash = text.match(/\b([a-fA-F0-9]{32})\b/);
      const id = text.replace(/\b[a-fA-F0-9]{32}\b/g, ' ').match(/\b(\d{5,12})\b/);
      if (hash && !value('tgApiHashInput')) authElement('tgApiHashInput').value = hash[1].toLowerCase();
      if (id && !value('tgApiIdInput')) authElement('tgApiIdInput').value = id[1];
    });
    authElement('saveTgKeysBtn').addEventListener('click', async () => {
      const snap = await runAuthAction(telegramAuth, () => apiJson(endpoints.tgKeys, 'POST', {
        api_id: value('tgApiIdInput'),
        api_hash: value('tgApiHashInput'),
        raw_text: value('tgKeysPasteInput'),
      }), 'Saving API keys to macOS Keychain…');
      const inSettings = !dom.settingsModal.hidden;
      if (inSettings) {
        setDrawerFeedback(authElement('tgKeysFeedback'),
          snap?.error || (snap ? 'Telegram API keys saved.' : authElement('tgAuthFeedback').textContent),
          !snap || snap.error ? 'error' : 'success');
      }
      if (!snap || snap.error) return;
      clearTelegramKeyFields();
      if (!inSettings && !tgDrawer.hidden) {
        telegramMode = 'qr';
        await startQr();
      }
    });
    bindAuthForm('tgPhoneForm', telegramAuth, endpoints.tgPhone, () => ({
      phone: value('tgPhoneInput'), send_ping: true,
    }), { pending: 'Requesting a Telegram code…' });
    bindAuthForm('tgCodeForm', telegramAuth, endpoints.tgCode, () => ({
      code: value('tgCodeInput'),
    }), { codeId: 'tgCodeInput', digits: () => telegramAuth.snapshot.code_length, pending: 'Checking Telegram code…' });
    bindAuthForm('tgPasswordForm', telegramAuth, endpoints.tgPassword, () => {
      const password = value('tgPasswordInput');
      authElement('tgPasswordInput').value = '';
      return { password };
    }, { pending: 'Checking Telegram password…', restoreFocus: 'tgPasswordInput' });

    authElement('connectIcloudBtn').addEventListener('click', async () => {
      tgDrawer.hidden = true;
      icDrawer.hidden = !icDrawer.hidden;
      if (icDrawer.hidden) return;
      const focusAtOpen = document.activeElement;
      const snap = await refreshAuthState(icloudAuth);
      if (icDrawer.hidden || icloudAuth.busy || document.activeElement !== focusAtOpen) return;
      if (!snap) {
        setDrawerFeedback(authElement(icloudAuth.feedback), 'Could not load iCloud sign-in. Close this panel and try again.', 'error');
      } else if (snap.state === 'needs_2fa') {
        authElement('ic2faInput').focus();
      } else if (snap.state === 'needs_2sa') {
        authElement('ic2saDeviceSelect').focus();
      } else {
        authElement(snap.invalid_credentials ? 'icPasswordInput' : 'icAppleIdInput').focus();
      }
    });
    authElement('closeIcloudDrawerBtn').addEventListener('click', () => {
      closeDrawer(icDrawer, 'connectIcloudBtn');
      authElement('icPasswordInput').value = '';
    });
    bindAuthForm('icCredentialsForm', icloudAuth, endpoints.icStart, () => {
      const password = value('icPasswordInput');
      authElement('icPasswordInput').value = '';
      return { apple_id: value('icAppleIdInput'), password };
    }, { pending: 'Signing in to Apple…', restoreFocus: 'icPasswordInput' });
    bindAuthForm('ic2faForm', icloudAuth, endpoints.ic2fa, () => ({
      code: value('ic2faInput'),
    }), { codeId: 'ic2faInput', digits: 6, pending: 'Checking Apple code…' });
    const trustedDevice = () => Number(value('ic2saDeviceSelect'));
    authElement('sendIc2saBtn').addEventListener('click', async () => {
      const snap = await runAuthAction(icloudAuth, () => apiJson(endpoints.ic2saSend, 'POST', {
        device_index: trustedDevice(),
      }), 'Sending Apple verification code…');
      if (snap && !snap.error && !icDrawer.hidden) authElement('ic2saCodeInput').focus();
    });
    bindAuthForm('ic2saForm', icloudAuth, endpoints.ic2saVerify, () => ({
      device_index: trustedDevice(), code: value('ic2saCodeInput'),
    }), { codeId: 'ic2saCodeInput', pending: 'Checking Apple code…' });

    const daemonBtn = document.getElementById('toggleDaemonBtn');
    if (daemonBtn) {
      daemonBtn.addEventListener('click', async () => {
        const isActive = daemonBtn.getAttribute('aria-checked') === 'true';
        daemonBtn.disabled = true;
        try {
          const url = isActive
            ? DAYVAULT_CONFIG.endpoints.daemonUninstall
            : DAYVAULT_CONFIG.endpoints.daemonInstall;
          await apiJson(url, 'POST', {});
          await fetchSourcesStatus();
          showToast({
            title: isActive ? 'Background startup removed' : 'Background startup enabled',
            message: isActive
              ? 'Automatic startup is off.'
              : 'DayVault will open automatically at login.',
            variant: 'success',
          });
        } catch (err) {
          showToast({
            title: 'Could not update background startup',
            message: err.message,
            variant: 'error',
          });
        } finally {
          daemonBtn.disabled = false;
        }
      });
    }
  }

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  // Boot DayVault UI
  document.addEventListener('DOMContentLoaded', () => {
    initTheme();
    bindEventListeners();
    hydrateInitialDashboard();
  });
})();
