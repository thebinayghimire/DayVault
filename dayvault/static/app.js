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
      metrics: '/api/metrics',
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
    ledgerPageSize: 15,
    maxActivityItems: 120,
  };

  /**
   * 2. APPLICATION STATE STORE
   */
  const state = {
    systemState: 'idle', // 'idle' | 'initiating' | 'syncing' | 'paused' | 'cancelling' | 'error'
    autoSyncMode: 'enabled', // 'enabled' | 'paused' | 'disabled'
    sseConnected: false,
    autoScrollActivity: true,
    activityCount: 0,
    lastFilename: '',
    metricsCache: {
      storageAvoidedBytes: null,
      totalBackedUpCount: null,
      icloudInventoryCount: null,
      successRatePct: null,
    },
    ledger: {
      page: 1,
      totalPages: 1,
      totalRecords: 0,
      filter: 'all',
      query: '',
      records: [],
    },
    settings: {
      original: {},
      draft: {},
      isDirty: false,
    },
    lastFocusedElement: null,
    sourcesInfo: {},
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
    autoSyncSegmented: document.getElementById('autoSyncSegmented'),

    // Metric Cards
    metricCards: {
      storageCard: document.getElementById('metricStorageAvoidedCard'),
      storageVal: document.getElementById('metricStorageAvoidedValue'),
      storageSub: document.getElementById('metricStorageAvoidedSub'),
      stagingFootprint: document.getElementById('metricStagingFootprint'),

      backedUpCard: document.getElementById('metricTotalBackedUpCard'),
      backedUpVal: document.getElementById('metricTotalBackedUpValue'),
      mediaSplit: document.getElementById('metricMediaSplit'),

      inventoryCard: document.getElementById('metricInventoryCard'),
      inventoryVal: document.getElementById('metricInventoryValue'),
      pendingCount: document.getElementById('metricPendingCount'),

      rateCard: document.getElementById('metricSuccessRateCard'),
      rateVal: document.getElementById('metricSuccessRateValue'),
      rateBar: document.getElementById('metricSuccessRateBar'),
    },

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
    ledgerFilterGroup: document.getElementById('ledgerFilterGroup'),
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

  function animateValue(el, startVal, endVal, formatter, duration = 380) {
    if (!el) return false;
    if (prefersReducedMotion() || document.hidden || startVal === null || startVal === endVal) {
      el.textContent = formatter(endVal);
      return false;
    }

    window.DayVaultMotion?.feedback?.flashMetric(el);

    if (activeAnimations.has(el)) {
      cancelAnimationFrame(activeAnimations.get(el));
    }

    const startTime = performance.now();
    const delta = endVal - startVal;

    function tick(now) {
      const elapsed = now - startTime;
      const progress = Math.min(elapsed / duration, 1);
      // Cubic ease-out
      const eased = 1 - Math.pow(1 - progress, 3);
      const current = startVal + delta * eased;
      el.textContent = formatter(current);

      if (progress < 1) {
        activeAnimations.set(el, requestAnimationFrame(tick));
      } else {
        el.textContent = formatter(endVal);
        activeAnimations.delete(el);
      }
    }

    activeAnimations.set(el, requestAnimationFrame(tick));
    return true;
  }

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
  function applySystemState(nextState, statusMeta = {}) {
    const normalized = String(nextState || 'idle').toLowerCase();
    state.systemState = normalized;

    // Ambient background lighting state
    const ambientState =
      normalized === 'syncing' || normalized === 'initiating'
        ? 'syncing'
        : normalized === 'paused'
        ? 'paused'
        : normalized === 'error'
        ? 'error'
        : 'idle';
    dom.body.dataset.systemState = ambientState;

    // Header pill
    dom.engineStatePill.dataset.state = ambientState;
    const stateLabels = {
      idle: 'System Idle',
      completed: 'System Idle',
      initiating: 'Preparing Backup',
      syncing: 'Syncing Library',
      paused: 'Sync Paused',
      cancelling: 'Cancelling Safely',
      error: 'Attention Required',
    };
    dom.engineStateLabel.textContent = stateLabels[normalized] || 'System Idle';

    // Sync Now Signature Button
    dom.syncNowBtn.dataset.syncState = normalized;
    dom.syncWorkstation.dataset.syncActive = String(
      normalized === 'syncing' || normalized === 'initiating'
    );

    if (normalized === 'initiating') {
      dom.syncNowLabel.textContent = 'Preparing Backup...';
      dom.syncNowBtn.disabled = true;
      dom.cancelSyncBtn.hidden = false;
    } else if (normalized === 'syncing') {
      dom.syncNowLabel.textContent = 'Syncing Your Library';
      dom.syncNowBtn.disabled = false;
      dom.cancelSyncBtn.hidden = false;
      dom.cancelSyncBtn.disabled = false;
      dom.cancelSyncLabel.textContent = 'Cancel';
    } else if (normalized === 'paused') {
      dom.syncNowLabel.textContent = 'Resume Sync';
      dom.syncNowBtn.disabled = false;
      dom.cancelSyncBtn.hidden = false;
    } else if (normalized === 'cancelling') {
      dom.syncNowLabel.textContent = 'Finishing Safe Op...';
      dom.syncNowBtn.disabled = true;
      dom.cancelSyncBtn.disabled = true;
      dom.cancelSyncLabel.textContent = 'Cancelling...';
    } else {
      dom.syncNowLabel.textContent = 'Sync Now';
      dom.syncNowBtn.disabled = false;
      dom.cancelSyncBtn.hidden = true;
    }

    if (statusMeta.last_sync_summary) {
      dom.lastSyncSummary.textContent = statusMeta.last_sync_summary;
    } else if (statusMeta.metrics?.last_success_timestamp) {
      dom.lastSyncSummary.textContent = `Last backup: ${formatDateTime(statusMeta.metrics.last_success_timestamp)} · Verified (${statusMeta.metrics.total || 0} items)`;
    }
  }

  /**
   * 7. METRICS RENDERING
   */
  function updateMetricsUI(data = {}) {
    const storageAvoided = Number(data.storage_avoided_bytes ?? data.bytes_saved ?? 0);
    const stagedBytes = Number(data.staging_bytes ?? data.buffer_bytes ?? 0);
    const totalBackedUp = Number(data.total_backed_up ?? data.uploaded_count ?? 0);
    const photosCount = Number(data.photos_backed_up ?? data.photos_count ?? 0);
    const videosCount = Number(data.videos_backed_up ?? data.videos_count ?? 0);
    const inventoryTotal = Number(data.icloud_inventory ?? data.total_icloud_items ?? 0);
    const pendingItems = Number(data.pending_count ?? Math.max(0, inventoryTotal - totalBackedUp));
    const successRate = Number(data.success_rate ?? data.backup_success_rate ?? 100);

    // Reveal from skeleton
    Object.values(dom.metricCards).forEach((el) => {
      if (el && el.classList?.contains('metric-card')) {
        el.dataset.loading = 'false';
      }
    });

    animateValue(
      dom.metricCards.storageVal,
      state.metricsCache.storageAvoidedBytes,
      storageAvoided,
      formatBytes
    );
    state.metricsCache.storageAvoidedBytes = storageAvoided;
    dom.metricCards.stagingFootprint.textContent = `${formatBytes(stagedBytes)} staged`;

    animateValue(
      dom.metricCards.backedUpVal,
      state.metricsCache.totalBackedUpCount,
      totalBackedUp,
      (v) => Math.round(v).toLocaleString()
    );
    state.metricsCache.totalBackedUpCount = totalBackedUp;
    dom.metricCards.mediaSplit.textContent = `${photosCount.toLocaleString()} photos · ${videosCount.toLocaleString()} videos`;

    animateValue(
      dom.metricCards.inventoryVal,
      state.metricsCache.icloudInventoryCount,
      inventoryTotal,
      (v) => Math.round(v).toLocaleString()
    );
    state.metricsCache.icloudInventoryCount = inventoryTotal;
    dom.metricCards.pendingCount.textContent = `${pendingItems.toLocaleString()} pending`;

    animateValue(
      dom.metricCards.rateVal,
      state.metricsCache.successRatePct,
      successRate,
      (v) => `${v.toFixed(1)}%`
    );
    state.metricsCache.successRatePct = successRate;
    dom.metricCards.rateBar.style.width = `${Math.max(0, Math.min(100, successRate))}%`;
  }

  async function fetchMetrics() {
    try {
      const res = await fetch(DAYVAULT_CONFIG.endpoints.metrics);
      if (!res.ok) return;
      const data = await res.json();
      updateMetricsUI(data);
    } catch {
      // Handled silently
    }
  }

  function updateAutoSyncUI(settings = {}) {
    if (!dom.autoSyncSegmented) return;
    let mode = 'enabled';
    if (settings.auto_sync_enabled === false) {
      mode = 'disabled';
    } else if (settings.automation_paused === true) {
      mode = 'paused';
    }
    state.autoSyncMode = mode;
    const buttons = dom.autoSyncSegmented.querySelectorAll('.segmented-pill__option');
    buttons.forEach((btn, idx) => {
      const match = btn.dataset.autosyncMode === mode;
      btn.classList.toggle('is-active', match);
      btn.setAttribute('aria-checked', String(match));
      if (match) {
        dom.autoSyncSegmented.style.setProperty('--active-index', String(idx));
      }
    });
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
        message = `iCloud scan: ${evt.discovered ?? evt.data?.discovered ?? 0} found, ${evt.pending ?? evt.data?.pending ?? 0} pending`;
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
  async function fetchLedger() {
    dom.ledgerSearchSpinner.hidden = false;
    if (state.ledger.records.length === 0) {
      dom.ledgerSkeleton.hidden = false;
    }

    try {
      const params = new URLSearchParams({
        page: String(state.ledger.page),
        limit: String(DAYVAULT_CONFIG.ledgerPageSize),
        filter: state.ledger.filter,
        q: state.ledger.query,
      });

      const res = await fetch(`${DAYVAULT_CONFIG.endpoints.ledger}?${params.toString()}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();

      state.ledger.records = Array.isArray(data.items || data.records) ? (data.items || data.records) : [];
      state.ledger.totalRecords = Number(data.total ?? state.ledger.records.length);
      state.ledger.totalPages = Math.max(1, Number(data.total_pages ?? Math.ceil(state.ledger.totalRecords / DAYVAULT_CONFIG.ledgerPageSize)));

      renderLedgerTable();
    } catch (err) {
      renderLedgerTable();
    } finally {
      dom.ledgerSearchSpinner.hidden = true;
      dom.ledgerSkeleton.hidden = true;
    }
  }

  function renderLedgerTable() {
    dom.ledgerTableBody.innerHTML = '';
    const records = state.ledger.records;
    dom.ledgerTotalCount.textContent = `${state.ledger.totalRecords.toLocaleString()} records`;

    if (records.length === 0) {
      dom.ledgerEmptyState.hidden = false;
      const hasActiveFilter = state.ledger.filter !== 'all' || state.ledger.query.length > 0;
      dom.ledgerResetFiltersBtn.hidden = !hasActiveFilter;
      dom.ledgerEmptyTitle.textContent = hasActiveFilter
        ? 'No matching media records'
        : 'No uploaded media records yet';
      dom.ledgerEmptySub.textContent = hasActiveFilter
        ? 'Try clearing your search query or switching the active filter pill.'
        : 'Start a synchronization session to verify and back up your iCloud library.';
      dom.ledgerRangeText.textContent = 'Showing 0 of 0 records';
      return;
    }

    dom.ledgerEmptyState.hidden = true;

    const fragment = document.createDocumentFragment();
    records.forEach((rec) => {
      const tr = document.createElement('tr');
      tr.tabIndex = 0;
      const filename = rec.filename || rec.name || 'Unnamed Asset';
      const mediaType = String(rec.media_type || rec.type || 'Photo');
      const sizeBytes = rec.file_size ?? rec.size_bytes ?? 0;
      const sha256 = String(rec.sha256 || rec.checksum || '');
      const tgMsgId = String(rec.telegram_message_id ?? rec.message_id ?? '--');
      const status = String(rec.status || 'verified').toLowerCase();
      const uploadedAt = rec.uploaded_at || rec.timestamp || '';

      tr.innerHTML = `
        <td>
          <div class="ledger-file-cell">
            <span class="ledger-file-cell__name" title="${escapeHtml(filename)}">${escapeHtml(filename)}</span>
            ${rec.is_live_photo ? '<span class="live-photo-badge" title="Apple Live Photo (Still + Motion Video Twin)">LIVE</span>' : ''}
          </div>
        </td>
        <td>${escapeHtml(mediaType)}</td>
        <td class="col-num tabular-nums">${formatBytes(sizeBytes)}</td>
        <td>
          ${
            sha256
              ? `<button type="button" class="copy-inline-btn" data-copy="${escapeHtml(sha256)}" data-label="SHA-256 checksum" title="Copy full SHA-256">
                  <span>${escapeHtml(sha256.slice(0, 10))}…${escapeHtml(sha256.slice(-6))}</span>
                </button>`
              : '<span class="mono-hash">--</span>'
          }
        </td>
        <td>
          ${
            tgMsgId && tgMsgId !== '--'
              ? `<button type="button" class="copy-inline-btn tabular-nums" data-copy="${escapeHtml(tgMsgId)}" data-label="Telegram Message ID" title="Copy Telegram Message ID">
                  <span>#${escapeHtml(tgMsgId)}</span>
                </button>`
              : '<span>--</span>'
          }
        </td>
        <td>
          <span class="status-badge status-badge--${escapeHtml(status)}">${escapeHtml(status.charAt(0).toUpperCase() + status.slice(1))}</span>
        </td>
        <td class="col-num tabular-nums">${escapeHtml(formatDateTime(uploadedAt))}</td>
      `;

      // Row click opens inspector drawer (unless clicking copy button)
      tr.addEventListener('click', (e) => {
        const copyBtn = e.target.closest('.copy-inline-btn');
        if (copyBtn) {
          e.stopPropagation();
          handleCopyInteraction(copyBtn, copyBtn.dataset.copy, copyBtn.dataset.label);
          return;
        }
        openRecordDrawer(rec);
      });

      tr.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          openRecordDrawer(rec);
        }
      });

      fragment.appendChild(tr);
    });

    dom.ledgerTableBody.appendChild(fragment);
    window.DayVaultMotion?.feedback?.staggerRows(dom.ledgerTableBody);

    const startIdx = (state.ledger.page - 1) * DAYVAULT_CONFIG.ledgerPageSize + 1;
    const endIdx = Math.min(state.ledger.totalRecords, startIdx + records.length - 1);
    dom.ledgerRangeText.textContent = `Showing ${startIdx}–${endIdx} of ${state.ledger.totalRecords.toLocaleString()} records`;
    dom.ledgerPageNumbers.innerHTML = `<span class="pagination-current">Page ${state.ledger.page} of ${state.ledger.totalPages}</span>`;
    dom.ledgerPrevBtn.disabled = state.ledger.page <= 1;
    dom.ledgerNextBtn.disabled = state.ledger.page >= state.ledger.totalPages;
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
    state.lastFocusedElement = document.activeElement;
    dom.openSettingsBtn.setAttribute('aria-expanded', 'true');
    loadSettingsFromBackend();

    const nav = window.DayVaultMotion?.navigation;
    if (nav) {
      nav.open(dom.settingsModal, {
        backdrop: dom.settingsBackdrop,
        returnFocus: state.lastFocusedElement,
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

    const nav = window.DayVaultMotion?.navigation;
    if (nav?.isOpen(dom.settingsModal)) {
      nav.close(dom.settingsModal, { returnFocus: state.lastFocusedElement });
      return;
    }
    dom.settingsBackdrop.hidden = true;
    dom.settingsModal.hidden = true;
    if (state.lastFocusedElement) {
      state.lastFocusedElement.focus();
    }
  }

  async function loadSettingsFromBackend() {
    try {
      const res = await fetch(DAYVAULT_CONFIG.endpoints.settings);
      if (!res.ok) return;
      const data = await res.json();
      state.settings.original = { ...data };
      state.settings.draft = { ...data };
      populateSettingsControls(data);
      markSettingsClean('All changes saved');
    } catch {
      // Keep current form defaults if endpoint is unreachable
    }
  }

  function populateSettingsControls(data) {
    dom.settingsForm.querySelectorAll('[data-setting-key]').forEach((ctrl) => {
      const key = ctrl.dataset.settingKey;
      if (!(key in data)) return;
      let val = data[key];
      if (key === 'media_scope') {
        if (val === 'photos_only') val = 'photos';
        if (val === 'videos_only') val = 'videos';
      }
      if (ctrl.getAttribute('role') === 'switch') {
        ctrl.setAttribute('aria-checked', String(Boolean(val)));
      } else {
        ctrl.value = String(val);
      }
    });
  }

  function collectSettingsDraft() {
    const draft = {};
    dom.settingsForm.querySelectorAll('[data-setting-key]').forEach((ctrl) => {
      const key = ctrl.dataset.settingKey;
      if (ctrl.getAttribute('role') === 'switch') {
        draft[key] = ctrl.getAttribute('aria-checked') === 'true';
      } else if (ctrl.type === 'number') {
        draft[key] = Number(ctrl.value);
      } else if (key === 'gphotos_sync_after') {
        draft[key] = String(ctrl.value || '').trim();
      } else {
        draft[key] = ctrl.value;
      }
    });
    return draft;
  }

  function checkSettingsDirty() {
    state.settings.draft = collectSettingsDraft();
    const isDirty = JSON.stringify(state.settings.draft) !== JSON.stringify(state.settings.original);
    state.settings.isDirty = isDirty;

    if (isDirty) {
      dom.settingsDirtyStatus.dataset.state = 'dirty';
      dom.settingsDirtyStatus.textContent = 'Unsaved changes';
      dom.saveSettingsBtn.disabled = false;
      dom.discardSettingsBtn.hidden = false;
    } else {
      markSettingsClean('All changes saved');
    }
  }

  function markSettingsClean(msg = 'All changes saved') {
    state.settings.isDirty = false;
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
        dom.connectionLabel.textContent = 'Live Telemetry';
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
    if (payload.system_state || payload.state) {
      applySystemState(payload.system_state || payload.state, payload);
    }

    if (payload.metrics) {
      updateMetricsUI(payload.metrics);
    }

    if (payload.health) {
      updateHealthUI(payload.health);
    }

    if (
      payload.event_type === 'sync_progress' ||
      payload.filename ||
      payload.progress !== undefined ||
      payload.phase
    ) {
      updateSyncProgressUI(payload);
    }

    if (payload.event_type === 'buffer_purged' || payload.buffer_purged === true) {
      triggerCleanupConfirmation(payload.remaining_buffer_bytes ?? 0);
    }

    if (payload.event_type === 'file_complete') {
      fetchLedger();
      fetchMetrics();
    }

    if (payload.event_type === 'session_complete') {
      applySystemState('idle', payload);
      updatePipelineStage(null, 'completed');
      dom.sessionCompleteCard.hidden = false;
      if (payload.summary) dom.sessionCompleteSummary.textContent = payload.summary;
      showToast({
        title: 'Backup Session Completed',
        message: payload.summary || 'All media verified and local buffer purged to 0 B.',
        variant: 'success',
      });
      fetchLedger();
      fetchMetrics();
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
  async function hydrateInitialDashboard() {
    try {
      const [statusRes, metricsRes, healthRes] = await Promise.allSettled([
        fetch(DAYVAULT_CONFIG.endpoints.status),
        fetch(DAYVAULT_CONFIG.endpoints.metrics),
        fetch(DAYVAULT_CONFIG.endpoints.health),
      ]);

      if (statusRes.status === 'fulfilled' && statusRes.value.ok) {
        const statusData = await statusRes.value.json();
        applySystemState(statusData.state || statusData.status || 'idle', statusData);
        if (statusData.sync_progress) updateSyncProgressUI(statusData.sync_progress);
        if (statusData.settings || statusData.scheduler) {
          updateAutoSyncUI(statusData.settings || statusData.scheduler);
        }
      }

      if (metricsRes.status === 'fulfilled' && metricsRes.value.ok) {
        const metricsData = await metricsRes.value.json();
        updateMetricsUI(metricsData);
      } else {
        updateMetricsUI({});
      }

      if (healthRes.status === 'fulfilled' && healthRes.value.ok) {
        const healthData = await healthRes.value.json();
        updateHealthUI(healthData);
      } else {
        updateHealthUI({});
      }
    } catch {
      updateMetricsUI({});
    }

    fetchRecentEvents();
    fetchLedger();
    fetchSourcesStatus({ syncAuthState: true });
    connectSSE();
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
    const selected = ['gphotos', 'both'].includes(state.sourcesInfo?.media_source);
    document.getElementById('gphotosAuthStatus').hidden = !busy && !(selected && gphotosAuthError);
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
      if (!res.ok) return null;
      const info = await res.json();
      if (revision !== sourcesStatusRevision) return null;
      state.sourcesInfo = info;
      if (syncAuthState) observeGphotosAuthorization(info);
      renderSourceChooser(info);
      return info;
    } catch {
      // Ignore if backend is offline.
      return null;
    }
  }

  function renderSourceChooser(info = state.sourcesInfo || {}) {
    const source = info.media_source || 'icloud';
    const heroBadge = document.getElementById('heroSourceBadge');
    const heroSubtitle = document.getElementById('heroSubtitle');
    if (heroBadge) {
      heroBadge.textContent =
        source === 'gphotos'
          ? 'GOOGLE PHOTOS → SHA-256 → TELEGRAM'
          : source === 'both'
          ? 'iCLOUD + GOOGLE PHOTOS → SHA-256 → TELEGRAM'
          : 'iCLOUD → SHA-256 → TELEGRAM';
    }
    if (heroSubtitle) {
      heroSubtitle.textContent =
        source === 'gphotos'
          ? 'Auto-syncs every new Google Photo to Telegram (append-only, never deletes backups).'
          : source === 'both'
          ? 'Unified append-only backup from iCloud Photos and Google Photos to Telegram.'
          : 'Your personal iCloud library, securely backed up to Telegram.';
    }

    document.querySelectorAll('.source-option-card').forEach((card) => {
      const active = card.dataset.sourceChoice === source;
      card.classList.toggle('is-selected', active);
      card.setAttribute('aria-checked', String(active));
    });

    const titleEl = document.getElementById('sourceStepsTitle');
    const listEl = document.getElementById('sourceStepsList');
    const connectBtn = document.getElementById('connectGphotosBtn');
    if (!titleEl || !listEl) return;

    const tgDone = Boolean(info.telegram_connected);
    const icDone = Boolean(info.icloud_authenticated);
    const gpDone = Boolean(info.gphotos_authenticated);
    const gpBusy = state.gphotosAuthInProgress;
    const daemonOn = Boolean(info.daemon_installed && info.daemon_running);

    const steps = [
      {
        done: tgDone,
        html: tgDone
          ? `<strong>Telegram Saved Messages:</strong> Connected${info.telegram_account ? ` as <code>${escapeHtml(info.telegram_account)}</code>` : ''} and ready.`
          : '<strong>Telegram Saved Messages:</strong> Click <em>Connect Telegram</em> below to scan a QR code or verify by phone.',
      },
    ];

    if (source === 'icloud' || source === 'both') {
      steps.push({
        done: icDone,
        html: icDone
          ? '<strong>Apple iCloud Photos:</strong> Trusted session active.'
          : '<strong>Apple iCloud Photos:</strong> Click <em>Connect iCloud</em> below to sign in with Apple ID and 2FA.',
      });
    }
    if (source === 'gphotos' || source === 'both') {
      steps.push({
        done: gpDone && !gpBusy,
        html: gpBusy
          ? '<strong>Google Photos:</strong> Waiting for sign-in.'
          : gpDone
          ? '<strong>Google Photos:</strong> Connected.'
          : '<strong>Google Photos:</strong> Sign-in required.',
      });
    }
    const gpCutoff = info.gphotos_sync_after || '';
    const gpIncludeOlder = Boolean(info.gphotos_include_older);
    const gpPolicyNote = gpIncludeOlder
      ? 'Full history enabled in Settings.'
      : gpCutoff
      ? `Only items taken on or after <code>${escapeHtml(gpCutoff.slice(0, 10))}</code> sync.`
      : 'Syncs newly added items from connection time forward.';
    steps.push({
      done: false,
      html: `<strong>Auto-Sync (Append-Only):</strong> Click <em>Activate Auto-Sync</em> below—${gpPolicyNote} Deletions in the cloud never delete your backups.`,
    });

    titleEl.textContent =
      source === 'gphotos'
        ? 'Setup Steps for Google Photos (Append-Only)'
        : source === 'both'
        ? 'Setup Steps for Both Sources (iCloud + Google Photos)'
        : 'Setup Steps for Apple iCloud Photos';

    listEl.innerHTML = steps
      .map((s) => `<li data-done="${s.done ? 'true' : 'false'}">${s.html}</li>`)
      .join('');

    const connectTgBtn = document.getElementById('connectTelegramBtn');
    if (connectTgBtn) {
      connectTgBtn.textContent = tgDone ? 'Reconnect Telegram' : 'Connect Telegram';
      connectTgBtn.classList.toggle('btn--primary', !tgDone);
      connectTgBtn.classList.toggle('btn--ghost', tgDone);
    }

    const connectIcBtn = document.getElementById('connectIcloudBtn');
    if (connectIcBtn) {
      connectIcBtn.hidden = !(source === 'icloud' || source === 'both');
      connectIcBtn.textContent = icDone ? 'Reconnect iCloud' : 'Connect iCloud';
      connectIcBtn.classList.toggle('btn--primary', !icDone);
      connectIcBtn.classList.toggle('btn--ghost', icDone);
    }

    if (connectBtn) {
      connectBtn.hidden = !(source === 'gphotos' || source === 'both');
      connectBtn.disabled = gpBusy;
      connectBtn.textContent = gpBusy
        ? 'Waiting for Google Sign-In…'
        : gphotosAuthError
        ? 'Retry Google Photos'
        : gpDone
        ? 'Reconnect Google Photos'
        : 'Connect Google Photos';
      connectBtn.classList.toggle('btn--primary', !gpDone);
      connectBtn.classList.toggle('btn--ghost', gpDone);
    }

    renderGphotosAuthStatus();

    const daemonBtn = document.getElementById('toggleDaemonBtn');
    if (daemonBtn) {
      daemonBtn.textContent = daemonOn ? 'Background Start: On' : 'Enable Background Start';
      daemonBtn.dataset.daemonActive = daemonOn ? 'true' : 'false';
    }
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

    // Primary Sync Now Action
    dom.syncNowBtn.addEventListener('click', async () => {
      dom.sessionCompleteCard.hidden = true;
      const current = state.systemState;
      const endpoint =
        current === 'paused'
          ? DAYVAULT_CONFIG.endpoints.syncResume
          : current === 'syncing'
          ? DAYVAULT_CONFIG.endpoints.syncPause
          : DAYVAULT_CONFIG.endpoints.syncStart;

      if (current === 'idle' || current === 'completed') {
        applySystemState('initiating');
      }

      try {
        const res = await fetch(endpoint, { method: 'POST' });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        applySystemState(data.state || (current === 'syncing' ? 'paused' : 'syncing'), data);
        showToast({
          title: current === 'syncing' ? 'Backup Paused' : 'Backup Session Started',
          message: data.message || 'Streaming iCloud assets through SHA-256 verification.',
          variant: 'info',
        });
      } catch (err) {
        applySystemState('idle');
        showToast({
          title: 'Could not start synchronization',
          message: 'Verify that the DayVault backend service is reachable.',
          variant: 'error',
        });
      }
    });

    // Safe Cancel Action
    dom.cancelSyncBtn.addEventListener('click', async () => {
      applySystemState('cancelling');
      try {
        const res = await fetch(DAYVAULT_CONFIG.endpoints.syncCancel, { method: 'POST' });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        applySystemState(data.state || 'idle', data);
        showToast({
          title: 'Backup Session Cancelled',
          message: 'Safe operation completed and transient staging purged.',
          variant: 'warning',
        });
      } catch {
        applySystemState('idle');
      }
    });

    // Auto-Sync Segmented Control
    dom.autoSyncSegmented.querySelectorAll('.segmented-pill__option').forEach((btn, idx) => {
      btn.addEventListener('click', async () => {
        const mode = btn.dataset.autosyncMode;
        dom.autoSyncSegmented.style.setProperty('--active-index', String(idx));
        dom.autoSyncSegmented.querySelectorAll('.segmented-pill__option').forEach((b, i) => {
          b.classList.toggle('is-active', i === idx);
          b.setAttribute('aria-checked', String(i === idx));
        });

        try {
          await fetch(DAYVAULT_CONFIG.endpoints.autoSync, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ mode }),
          });
          showToast({
            title: `Auto-Sync ${mode.charAt(0).toUpperCase() + mode.slice(1)}`,
            variant: 'info',
            duration: 2400,
          });
        } catch {
          // Handled silently if backend is offline
        }
      });
    });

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

    dom.ledgerFilterGroup.querySelectorAll('.segmented-pill__option').forEach((btn, idx) => {
      btn.addEventListener('click', () => {
        dom.ledgerFilterGroup.style.setProperty('--active-index', String(idx));
        dom.ledgerFilterGroup.querySelectorAll('.segmented-pill__option').forEach((b, i) => {
          b.classList.toggle('is-active', i === idx);
          b.setAttribute('aria-selected', String(i === idx));
        });
        state.ledger.filter = btn.dataset.filter;
        state.ledger.page = 1;
        fetchLedger();
      });
    });

    dom.ledgerResetFiltersBtn.addEventListener('click', () => {
      dom.ledgerSearchInput.value = '';
      dom.ledgerSearchClearBtn.hidden = true;
      state.ledger.query = '';
      state.ledger.filter = 'all';
      state.ledger.page = 1;
      dom.ledgerFilterGroup.style.setProperty('--active-index', '0');
      dom.ledgerFilterGroup.querySelectorAll('.segmented-pill__option').forEach((b, i) => {
        b.classList.toggle('is-active', i === 0);
        b.setAttribute('aria-selected', String(i === 0));
      });
      fetchLedger();
    });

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
    });

    dom.settingsForm.querySelectorAll('.os-switch').forEach((switchBtn) => {
      switchBtn.addEventListener('click', () => {
        const current = switchBtn.getAttribute('aria-checked') === 'true';
        switchBtn.setAttribute('aria-checked', String(!current));
        checkSettingsDirty();
      });
    });

    dom.settingsForm.addEventListener('input', checkSettingsDirty);

    dom.discardSettingsBtn.addEventListener('click', () => {
      populateSettingsControls(state.settings.original);
      markSettingsClean('Changes reverted');
    });

    dom.settingsForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      dom.saveSettingsBtn.disabled = true;
      dom.saveSettingsBtnLabel.textContent = 'Saving…';

      try {
        const payload = collectSettingsDraft();
        const res = await fetch(DAYVAULT_CONFIG.endpoints.settings, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        state.settings.original = { ...payload };
        markSettingsClean('Preferences saved');
        showToast({ title: 'Settings saved', variant: 'success', duration: 2600 });
      } catch {
        dom.saveSettingsBtn.disabled = false;
        showToast({
          title: 'Failed to save preferences',
          message: 'Backend did not confirm settings update.',
          variant: 'error',
        });
      } finally {
        dom.saveSettingsBtnLabel.textContent = 'Save Preferences';
      }
    });

    // Global Keyboard Shortcuts ('/' for search, 'Escape' for modals/drawers)
    document.addEventListener('keydown', (e) => {
      const galleryView = document.getElementById('galleryView');
      const galleryOpen = galleryView && !galleryView.hidden;
      if (e.key === '/' && document.activeElement.tagName !== 'INPUT' && !galleryOpen) {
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

    // Clickable Photo Source Chooser
    document.querySelectorAll('.source-option-card').forEach((card) => {
      card.addEventListener('click', async () => {
        const choice = card.dataset.sourceChoice;
        if (!choice) return;
        const wantsGphotos = choice === 'gphotos' || choice === 'both';
        try {
          showToast({
            title:
              choice === 'gphotos'
                ? 'Google Photos selected — opening sign-in…'
                : choice === 'both'
                ? 'Both sources selected — opening Google Photos sign-in…'
                : 'Apple iCloud Photos selected',
            message: wantsGphotos
              ? 'Complete Google login in the local browser window; DayVault saves your session locally.'
              : '',
            variant: 'success',
            duration: wantsGphotos ? 6000 : 2400,
          });
          // Start authorization before saving the source selection so any
          // scheduler wake triggered by the settings update waits for sign-in
          // instead of opening the browser profile first.
          if (wantsGphotos) {
            await startGphotosAuthorization();
          }
          const res = await fetch(DAYVAULT_CONFIG.endpoints.settings, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ media_source: choice }),
          });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          await fetchSourcesStatus({ syncAuthState: true });
        } catch {
          showToast({ title: 'Could not update photo source', variant: 'error' });
        }
      });
    });

    const toggleStepsBtn = document.getElementById('toggleSourceStepsBtn');
    const stepsBox = document.getElementById('sourceStepsBox');
    if (toggleStepsBtn && stepsBox) {
      toggleStepsBtn.addEventListener('click', () => {
        const nextHidden = !stepsBox.hidden;
        stepsBox.hidden = nextHidden;
        toggleStepsBtn.setAttribute('aria-expanded', String(!nextHidden));
        toggleStepsBtn.textContent = nextHidden ? 'Show Steps' : 'Hide Steps';
      });
    }

    const connectGphotosBtn = document.getElementById('connectGphotosBtn');
    if (connectGphotosBtn) {
      connectGphotosBtn.addEventListener('click', () => {
        startGphotosAuthorization();
      });
    }

    const activateAutoSyncBtn = document.getElementById('activateSourceAutoSyncBtn');
    if (activateAutoSyncBtn) {
      activateAutoSyncBtn.addEventListener('click', async () => {
        try {
          const res = await fetch(DAYVAULT_CONFIG.endpoints.autoSync, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ mode: 'enabled' }),
          });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          const enabledBtn = dom.autoSyncSegmented?.querySelector('[data-autosync-mode="enabled"]');
          if (enabledBtn) enabledBtn.click();
          showToast({ title: 'Auto-Sync activated', variant: 'success', duration: 2400 });
        } catch {
          showToast({ title: 'Could not activate Auto-Sync', variant: 'error' });
        }
      });
    }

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
  let editTelegramKeys = false;

  function authElement(id) {
    return document.getElementById(id);
  }

  function setDrawerFeedback(el, message, variant = 'info') {
    if (el.textContent !== message) el.textContent = message;
    el.hidden = !message;
    el.dataset.variant = variant;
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
    if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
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
    authElement('tgKeysSection').hidden = snap.has_keys ? !editTelegramKeys : snap.has_keys === undefined;
    const editBtn = authElement('editTgKeysBtn');
    editBtn.hidden = !snap.has_keys;
    editBtn.disabled = Boolean(telegramAuth.busy);
    editBtn.setAttribute('aria-expanded', String(editTelegramKeys));
    authElement('saveTgKeysBtn').disabled = Boolean(telegramAuth.busy);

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
    const button = form.querySelector('button[type="submit"]');
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (auth.busy || button.disabled) return;
      if (digits && codeInput.value.length !== digits) {
        setDrawerFeedback(authElement(auth.feedback), `Enter the ${digits}-digit verification code.`, 'error');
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
        codeInput.value = codeInput.value.replace(/\D/g, '').slice(0, digits);
        if (codeInput.value.length === digits && !button.disabled) form.requestSubmit(button);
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

    authElement('connectTelegramBtn').addEventListener('click', async () => {
      icDrawer.hidden = true;
      tgDrawer.hidden = !tgDrawer.hidden;
      if (tgDrawer.hidden) return;
      telegramMode = null;
      editTelegramKeys = false;
      const snap = await refreshAuthState(telegramAuth);
      if (tgDrawer.hidden || telegramAuth.busy) return;
      if (!snap) {
        setDrawerFeedback(authElement(telegramAuth.feedback), 'Could not load Telegram sign-in. Close this panel and try again.', 'error');
      } else if (snap.has_keys && ['idle', 'failed', 'completed'].includes(snap.state)) {
        telegramMode = 'qr';
        await startQr();
      } else if (snap.state === 'needs_code') {
        authElement('tgCodeInput').focus();
      } else if (snap.state === 'needs_password') {
        authElement('tgPasswordInput').focus();
      }
    });
    authElement('closeTelegramDrawerBtn').addEventListener('click', () => {
      closeDrawer(tgDrawer, 'connectTelegramBtn');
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
    authElement('editTgKeysBtn').addEventListener('click', () => {
      editTelegramKeys = !editTelegramKeys;
      telegramAuth.render(telegramAuth.snapshot, telegramAuth.snapshot);
      if (editTelegramKeys) authElement('tgKeysPasteInput').focus();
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
      if (!snap) return;
      for (const id of ['tgApiIdInput', 'tgApiHashInput', 'tgKeysPasteInput']) authElement(id).value = '';
      editTelegramKeys = false;
      telegramMode = 'qr';
      await startQr();
    });
    bindAuthForm('tgPhoneForm', telegramAuth, endpoints.tgPhone, () => ({
      phone: value('tgPhoneInput'), send_ping: true,
    }), { pending: 'Requesting a Telegram code…' });
    bindAuthForm('tgCodeForm', telegramAuth, endpoints.tgCode, () => ({
      code: value('tgCodeInput'),
    }), { codeId: 'tgCodeInput', digits: 5, pending: 'Checking Telegram code…' });
    bindAuthForm('tgPasswordForm', telegramAuth, endpoints.tgPassword, () => {
      const password = value('tgPasswordInput');
      authElement('tgPasswordInput').value = '';
      return { password };
    }, { pending: 'Checking Telegram password…', restoreFocus: 'tgPasswordInput' });

    authElement('connectIcloudBtn').addEventListener('click', async () => {
      tgDrawer.hidden = true;
      icDrawer.hidden = !icDrawer.hidden;
      if (icDrawer.hidden) return;
      const snap = await refreshAuthState(icloudAuth);
      if (icDrawer.hidden || icloudAuth.busy) return;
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
        const isActive = daemonBtn.dataset.daemonActive === 'true';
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
              ? 'DayVault will no longer launch automatically at login.'
              : 'DayVault LaunchAgent installed and running at login.',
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
