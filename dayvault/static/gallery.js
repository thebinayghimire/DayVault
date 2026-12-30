/**
 * DAYVAULT GALLERY CONTROLLER
 * Date-organized photo browser: timeline, filters, search, places, lightbox,
 * selection + bulk restore. Read-only; runs entirely against SQLite-backed
 * read APIs. Zero external dependencies.
 */
(() => {
  'use strict';

  const TL = window.DayVaultTimeline;
  if (!TL) return;

  const LIGHTBOX = window.DayVaultLightbox;

  const state = {
    items: [],               // flat list of loaded assets (newest first)
    days: new Map(),         // dateKey -> { count, elements }
    cursor: null,
    total: 0,
    loading: false,
    done: false,
    filters: { kind: '' },
    timeline: null,
    lastQuery: '',
    queryTimer: null,
    selectMode: false,
    selected: new Set(),
    placesOpen: false,
    pageSize: 80,
  };

  const dom = {};
  let loader = null;

  // ---------------------------------------------------------------------
  // Small DOM + toast helpers
  // ---------------------------------------------------------------------
  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    return TL.escapeHtml(value);
  }

  function toast({ title, message = '', variant = 'info' }) {
    const viewport = $('toastViewport');
    if (!viewport) return;
    while (viewport.children.length >= 3) viewport.firstElementChild.remove();
    const item = document.createElement('div');
    item.className = 'toast-item';
    item.dataset.variant = variant;
    const dot = document.createElement('span');
    dot.className = 'toast-item__dot';
    const content = document.createElement('div');
    content.className = 'toast-item__content';
    const t = document.createElement('strong');
    t.className = 'toast-item__title';
    t.textContent = title;
    content.appendChild(t);
    if (message) {
      const d = document.createElement('span');
      d.className = 'toast-item__desc';
      d.textContent = message;
      content.appendChild(d);
    }
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'toast-item__close';
    close.textContent = '×';
    close.setAttribute('aria-label', 'Dismiss notification');
    close.addEventListener('click', () => item.remove());
    item.append(dot, content, close);
    viewport.appendChild(item);
    setTimeout(() => {
      item.classList.add('is-leaving');
      setTimeout(() => item.remove(), 220);
    }, 4200);
  }

  // ---------------------------------------------------------------------
  // API calls
  // ---------------------------------------------------------------------
  async function api(path, options = {}) {
    const response = await fetch(path, options);
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
    if (!response.ok) {
      throw new Error((payload && payload.error) || `Request failed (${response.status})`);
    }
    return payload;
  }

  function queryString(filters) {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(filters)) {
      if (value === undefined || value === null || value === '') continue;
      if (key === 'favorite' || key === 'has_gps') {
        if (value) params.set(key, '1');
        continue;
      }
      params.set(key, String(value));
    }
    const text = params.toString();
    return text ? `?${text}` : '';
  }

  // ---------------------------------------------------------------------
  // View switching
  // ---------------------------------------------------------------------
  function showGallery() {
    const shell = $('galleryView');
    const dashboard = $('mainContent');
    shell.hidden = false;
    $('skipContentLink').href = '#galleryView';
    if (dashboard) dashboard.setAttribute('hidden', '');
    document.querySelectorAll('[data-view-target]').forEach((btn) => {
      const active = btn.dataset.viewTarget === 'gallery';
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    window.requestAnimationFrame(() => window.scrollTo(0, 0));
  }

  function showDashboard() {
    const shell = $('galleryView');
    const dashboard = $('mainContent');
    shell.hidden = true;
    $('skipContentLink').href = '#mainContent';
    if (dashboard) dashboard.removeAttribute('hidden');
    document.querySelectorAll('[data-view-target]').forEach((btn) => {
      const active = btn.dataset.viewTarget === 'dashboard';
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    if (state.placesOpen) togglePlaces(false);
  }

  // ---------------------------------------------------------------------
  // Filters, chips, suggestions
  // ---------------------------------------------------------------------
  function setFilter(key, value, { silent = false } = {}) {
    if (value === null || value === undefined || value === '') {
      delete state.filters[key];
    } else {
      state.filters[key] = value;
    }
    if (!silent) {
      renderChips();
      reloadTimeline();
    }
  }

  function renderChips() {
    const wrap = $('galleryActiveChips');
    wrap.textContent = '';
    const labels = {
      q: 'Search', person: 'Person', label: 'Label', album: 'Album',
      place: 'Place', city: 'City', country: 'Country', day: 'Day',
    };
    const entries = Object.entries(state.filters).filter(([key]) => key !== 'kind');
    for (const [key, value] of entries) {
      if (!value) continue;
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'gallery-chip';
      const nameKey = key in labels ? labels[key] : key;
      chip.title = `Remove ${nameKey} filter`;
      chip.innerHTML = `${escapeHtml(nameKey)}: <strong>${escapeHtml(String(value))}</strong><span class="gallery-chip__x" aria-hidden="true">×</span>`;
      chip.addEventListener('click', () => {
        setFilter(key, '');
        // heatmap / sidebar buttons also deactivate
        if (key === 'day') {
          document.querySelectorAll('.gallery-heatmap__day.is-active').forEach((el) => el.classList.remove('is-active'));
        }
      });
      wrap.appendChild(chip);
    }
    if (!entries.length) wrap.hidden = true;
    else wrap.hidden = false;
  }

  let suggestionLock = 0;
  function onSearchInput() {
    const input = $('gallerySearchInput');
    const value = input.value.trim();
    $('gallerySearchClearBtn').hidden = !input.value;

    if (value === state.lastQuery) return;
    state.lastQuery = value;
    clearTimeout(state.queryTimer);

    if (!value) {
      if (state.filters.q) setFilter('q', '');
      hideSuggestions();
      return;
    }
    state.queryTimer = setTimeout(async () => {
      const current = value;
      $('gallerySearchSpinner').hidden = false;
      suggestionLock += 1;
      const lockId = suggestionLock;
      try {
        const payload = await api(`/api/gallery/suggest${queryString({ q: current })}`);
        if (lockId !== suggestionLock) return;
        renderSuggestions(payload, current);
      } catch {
        hideSuggestions();
      } finally {
        if (lockId === suggestionLock) $('gallerySearchSpinner').hidden = true;
      }
    }, 220);
  }

  function renderSuggestions(payload, query) {
    const box = $('gallerySuggestions');
    box.textContent = '';
    const groups = [
      ['People', payload.people || [], 'person'],
      ['Labels', payload.labels || [], 'label'],
      ['Albums', payload.albums || [], 'album'],
      ['Places', payload.places || [], 'place'],
      ['Filenames', payload.filenames || [], 'q'],
    ];
    let hasAny = false;
    for (const [name, values, kind] of groups) {
      if (!values.length) continue;
      hasAny = true;
      const header = document.createElement('div');
      header.className = 'gallery-suggestion-group';
      header.textContent = name;
      box.appendChild(header);
      for (const value of values.slice(0, 6)) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'gallery-suggestion';
        button.dataset.value = String(value);
        const span = document.createElement('span');
        span.textContent = String(value);
        const kindEl = document.createElement('span');
        kindEl.className = 'gallery-suggestion__kind';
        kindEl.textContent = kind === 'q' ? 'file' : kind;
        button.append(span, kindEl);
        button.addEventListener('click', () => {
          $('gallerySearchInput').value = '';
          $('gallerySearchClearBtn').hidden = true;
          $('gallerySearchInput').blur();
          hideSuggestions();
          if (kind === 'q') setFilter('q', String(value));
          else if (kind === 'place') setFilter('place', String(value));
          else setFilter(kind, String(value));
        });
        box.appendChild(button);
      }
    }
    if (!hasAny) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'gallery-suggestion';
      const span = document.createElement('span');
      span.textContent = `Search “${query}”`;
      const kindEl = document.createElement('span');
      kindEl.className = 'gallery-suggestion__kind';
      kindEl.textContent = 'all';
      button.append(span, kindEl);
      button.addEventListener('click', () => {
        $('gallerySearchInput').blur();
        hideSuggestions();
        setFilter('q', query);
      });
      box.appendChild(button);
    }
    box.hidden = false;
    $('gallerySearchInput').setAttribute('aria-expanded', 'true');
  }

  function hideSuggestions() {
    const box = $('gallerySuggestions');
    box.hidden = true;
    box.textContent = '';
    $('gallerySearchInput').setAttribute('aria-expanded', 'false');
  }

  // ---------------------------------------------------------------------
  // Sidebar: tags, places, heatmap
  // ---------------------------------------------------------------------
  async function refreshSidebar() {
    const suggest = await api('/api/gallery/suggest').catch(() => null);
    if (suggest) renderTagCloud(suggest);
    const places = await api('/api/gallery/places?limit=12').catch(() => null);
    if (places) renderPlaceList(places.places || []);
    const timeline = await api('/api/gallery/timeline').catch(() => null);
    if (timeline) {
      state.timeline = timeline;
      renderYearSelect();
      renderScrubber();
      updateTimelineSummary();
    }
  }

  function renderTagCloud(payload) {
    const cloud = $('galleryTagCloud');
    cloud.textContent = '';
    const people = (payload.people || []).slice(0, 14);
    const labels = (payload.labels || []).slice(0, 10);
    for (const value of people) {
      const tag = document.createElement('button');
      tag.type = 'button';
      tag.className = 'gallery-tag';
      tag.dataset.kind = 'person';
      tag.textContent = value;
      tag.addEventListener('click', () => applyTag('person', value, tag));
      cloud.appendChild(tag);
    }
    for (const value of labels) {
      const tag = document.createElement('button');
      tag.type = 'button';
      tag.className = 'gallery-tag';
      tag.dataset.kind = 'label';
      tag.textContent = value;
      tag.addEventListener('click', () => applyTag('label', value, tag));
      cloud.appendChild(tag);
    }
    if (!cloud.children.length) {
      cloud.innerHTML = '<span class="gallery-place__count gallery-place__count--empty">No tags indexed yet</span>';
    }
  }

  function applyTag(kind, value, element) {
    const current = state.filters[kind];
    if (current === value) {
      setFilter(kind, '');
      element.classList.remove('is-active');
    } else {
      setFilter(kind, value);
      document.querySelectorAll('.gallery-tag').forEach((el) => el.classList.remove('is-active'));
      element.classList.add('is-active');
    }
  }

  function renderPlaceList(places) {
    const list = $('galleryPlaceList');
    list.textContent = '';
    for (const place of places.slice(0, 8)) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'gallery-place';
      button.innerHTML = `<span class="gallery-place__pin" aria-hidden="true">📍</span>${escapeHtml(place.label)}<span class="gallery-place__count">${place.count}</span>`;
      button.addEventListener('click', () => {
        setFilter('place', place.label);
        window.scrollTo({ top: 0, behavior: 'smooth' });
      });
      list.appendChild(button);
    }
    if (!list.children.length) {
      list.innerHTML = '<span class="gallery-place__count">No places indexed yet</span>';
    }
  }

  function renderYearSelect() {
    const select = $('galleryHeatmapYear');
    const years = state.timeline.years || [];
    const current = select.value;
    select.textContent = '';
    for (const year of years) {
      const option = document.createElement('option');
      option.value = year.year;
      option.textContent = `${year.year} · ${year.count} ${year.count === 1 ? 'asset' : 'assets'}`;
      select.appendChild(option);
    }
    if (current && [...select.options].some((o) => o.value === current)) select.value = current;
    else if (years.length) select.value = years[0].year;
    select.hidden = !years.length;
    if (years.length) loadHeatmap(select.value);
  }

  async function loadHeatmap(year) {
    const heat = await api(`/api/gallery/heatmap${queryString({ year })}`).catch(() => null);
    if (!heat) return;
    TL.renderHeatmap($('galleryHeatmap'), heat.days, Number(heat.year), {
      onDay: (date) => {
        document.querySelectorAll('.gallery-heatmap__day.is-active').forEach((el) => el.classList.remove('is-active'));
        setFilter('day', date);
        const found = [...$('galleryHeatmap').children].find((el) => el.dataset.date === date);
        if (found) found.classList.add('is-active');
        window.scrollTo({ top: 0, behavior: 'smooth' });
      },
    });
  }

  // ---------------------------------------------------------------------
  // Scrubber: year + month quick jump
  // ---------------------------------------------------------------------
  function renderScrubber() {
    const scrubber = $('galleryScrubber');
    scrubber.textContent = '';
    const years = state.timeline ? state.timeline.years || [] : [];
    for (const year of years) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'gallery-scrubber__year';
      button.dataset.year = year.year;
      button.textContent = year.year;
      button.title = `${year.year} · ${year.count} assets`;
      button.addEventListener('click', () => scrollToDay(null, String(year.year)));
      scrubber.appendChild(button);
      const months = state.timeline.months && state.timeline.months[year.year];
      if (months) {
        for (const month of months) {
          const monthBtn = document.createElement('button');
          monthBtn.type = 'button';
          monthBtn.className = 'gallery-scrubber__month';
          monthBtn.dataset.month = month.month;
          monthBtn.textContent = TL.MONTHS_SHORT[month.month - 1];
          monthBtn.addEventListener('click', () => scrollToDay(String(month.month).padStart(2, '0'), String(year.year)));
          scrubber.appendChild(monthBtn);
        }
      }
    }
  }

  function updateTimelineSummary() {
    const years = state.timeline ? state.timeline.years || [] : [];
    const total = (state.timeline && state.timeline.days || []).reduce((sum, day) => sum + day.count, 0);
    const text = total ? `${total} assets · ${state.timeline.days.length} capture days · ${years.length} years` : 'No photos captured yet';
    $('gallerySubtitle').textContent = text;
  }

  function scrollToDay(month, year) {
    const sections = [...document.querySelectorAll('.gallery-day')];
    let target = null;
    for (const section of sections) {
      const date = section.dataset.date || '';
      if (!date.startsWith(year)) continue;
      if (!month || date.slice(5, 7) === month) {
        target = section;
        break;
      }
    }
    if (!target) {
      const first = sections.find((section) => (section.dataset.date || '').startsWith(year));
      if (first) target = first;
    }
    if (!target) return;
    target.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  // ---------------------------------------------------------------------
  // Timeline rendering + pagination
  // ---------------------------------------------------------------------
  function activeQuery(extra = {}) {
    const filters = {};
    for (const [key, value] of Object.entries(state.filters)) {
      if (value !== undefined && value !== null && value !== '') filters[key] = value;
    }
    filters.limit = state.pageSize;
    Object.assign(filters, extra);
    delete filters.cursor;
    return filters;
  }

  async function loadTimeline(reset) {
    if (state.loading) return;
    state.loading = true;
    $('galleryStatusLine').textContent = reset ? 'Loading timeline…' : 'Loading more…';
    try {
      const filters = activeQuery();
      if (!reset && state.cursor) filters.cursor = state.cursor;
      const payload = await api(`/api/gallery/assets${queryString(filters)}`);
      $('galleryEmpty').hidden = true;
      state.total = payload.total;
      if (reset) {
        state.days.clear();
        state.items = [];
        $('galleryTimeline').textContent = '';
      }
      appendItems(payload.items || []);
      state.cursor = payload.next_cursor || null;
      state.done = !state.cursor;
      updateStatusLine();
      if (!state.items.length) {
        showEmpty();
      }
    } catch (error) {
      toast({ title: 'Timeline request failed', message: error.message, variant: 'warning' });
    } finally {
      state.loading = false;
    }
  }

  function reloadTimeline() {
    CANCELLED = { cancelled: false };
    state.cursor = null;
    state.done = false;
    $('galleryTimeline').textContent = '';
    state.days.clear();
    state.items = [];
    loadTimeline(true);
  }

  function updateStatusLine() {
    if (!state.items.length) return;
    const filtersCount = Object.keys(activeQuery()).filter((k) => k !== 'limit').length;
    const label = filtersCount > 1 ? `${state.total} matching assets` : `${state.total} assets`;
    const rest = state.done ? (state.items.length === state.total ? '' : ` · ${state.items.length} loaded`) : ` · scrolling for more…`;
    $('galleryStatusLine').textContent = `${label}${rest}`;
  }

  let CANCELLED = { cancelled: false };

  function appendItems(items) {
    if (!items.length) return;
    for (const item of items) state.items.push(item);
    const grouped = TL.groupByDay(items);
    for (const [dateKey, dayItems] of grouped) {
      let day = state.days.get(dateKey);
      if (!day) {
        day = createDaySection(dateKey);
        state.days.set(dateKey, day);
        $('galleryTimeline').appendChild(day.section);
      }
      day.items.push(...dayItems);
      for (const asset of dayItems) {
        const cell = createCell(asset);
        day.grid.appendChild(cell.button);
        day.count += 1;
        loader.observe(cell.image);
        registerCell(asset, day, cell);
      }
      day.countEl.textContent = `${day.count} ${day.count === 1 ? 'asset' : 'assets'}`;
    }
    if (state.placesOpen) togglePlaces(false);
  }

  function createDaySection(dateKey) {
    const section = document.createElement('section');
    section.className = 'gallery-day';
    section.dataset.date = dateKey;
    const header = document.createElement('header');
    header.className = 'gallery-day__header';
    const title = document.createElement('h2');
    title.className = 'gallery-day__title';
    title.textContent = TL.formatDay(dateKey);
    const weekday = document.createElement('span');
    weekday.className = 'gallery-day__weekday';
    weekday.textContent = TL.weekday(dateKey);
    const count = document.createElement('span');
    count.className = 'gallery-day__count tabular-nums';
    const grid = document.createElement('div');
    grid.className = 'gallery-grid';
    header.append(title, weekday, count);
    section.append(header, grid);
    return { section, grid, items: [], count: 0, countEl: count };
  }

  function createCell(asset) {
    const made = TL.createCell(asset, { selectMode: state.selectMode, selected: state.selected.has(String(asset.id)) });
    // placeholder as gradient from asset colors
    return made;
  }

  function registerCell(asset, day, cell) {
    cell.button.addEventListener('click', () => {
      if (state.selectMode) {
        toggleSelect(asset, cell.button);
        return;
      }
      openLightbox(asset.id);
    });
    const image = cell.button.querySelector('img');
    image.addEventListener('load', () => {
      cell.button.dataset.loaded = 'true';
    });
  }

  function toggleSelect(asset, button) {
    const id = String(asset.id);
    if (state.selected.has(id)) {
      state.selected.delete(id);
      button.classList.remove('is-selected');
      button.setAttribute('aria-pressed', 'false');
    } else {
      state.selected.add(id);
      button.classList.add('is-selected');
      button.setAttribute('aria-pressed', 'true');
    }
    $('gallerySelectionCount').textContent = String(state.selected.size);
    $('galleryRestoreSelectedBtn').hidden = state.selected.size === 0;
  }

  function showEmpty() {
    const empty = $('galleryEmpty');
    empty.hidden = false;
    const hasFilters = Object.keys(activeQuery()).some((k) => k !== 'limit');
    $('galleryEmptyTitle').textContent = hasFilters ? 'Nothing matches those filters' : 'No memories here yet';
    $('galleryEmptySub').textContent = hasFilters
      ? 'Try clearing a filter or using a different search.'
      : 'Run `dayvault backfill-metadata` to index older uploads and see them here.';
    $('galleryResetBtn').hidden = !hasFilters;
    $('galleryStatusLine').textContent = '0 matching assets';
  }

  // ---------------------------------------------------------------------
  // Lightbox integration
  // ---------------------------------------------------------------------
  function openLightbox(assetId) {
    const index = state.items.findIndex((item) => item.id === assetId);
    if (index < 0) return;
    LIGHTBOX.open(state.items, index, {
      onIndexChange: (newIndex) => {
        document.getElementById('galleryLbTitle').dataset.assetId = String(state.items[newIndex].id);
      },
      onNeedMore: () => { if (!state.done && !state.loading) loadTimeline(false); },
      onNeedDetail: (item) => { if (item) fetchDetail(item.id); },
      onFetch: (item) => { void fetchFromTelegram(item.id); },
      onClose: () => {},
    });
  }

  async function fetchDetail(assetId) {
    try {
      const payload = await api(`/api/gallery/assets/${assetId}`);
      LIGHTBOX.setDetail(payload.item);
    } catch {
      /* detail is best-effort */
    }
  }

  async function fetchFromTelegram(assetId) {
    if (document.body.dataset.demo === 'true') return;
    LIGHTBOX.setMediaState({ state: 'queued', percent: 0, error: null });
    try {
      await api(`/api/gallery/assets/${assetId}/fetch`, { method: 'POST' });
    } catch (error) {
      LIGHTBOX.setMediaState({ state: 'error', error: error.message });
      return;
    }
    const deadline = Date.now() + 10 * 60 * 1000;
    while (Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      try {
        const detail = await api(`/api/gallery/assets/${assetId}`);
        const media = detail.item && detail.item.media_state;
        if (media) {
          LIGHTBOX.setMediaState(media);
          if (media.state === 'success' || media.state === 'error') return;
        }
      } catch {
        /* transient failure while polling */
      }
    }
  }

  async function restoreOne(assetId) {
    try {
      const payload = await api(`/api/gallery/assets/${assetId}/restore`, { method: 'POST' });
      toast({ title: `Restore ${payload.restore && payload.restore.state === 'started' ? 'started' : 'queued'}`, message: `Asset ${assetId} will be downloaded on demand.`, variant: 'info' });
      return true;
    } catch (error) {
      toast({ title: 'Restore failed', message: error.message, variant: 'error' });
      return false;
    }
  }

  // ---------------------------------------------------------------------
  // Selection + bulk restore
  // ---------------------------------------------------------------------
  function enterSelectMode() {
    state.selectMode = true;
    state.selected.clear();
    $('gallerySelectBtn').setAttribute('aria-pressed', 'true');
    $('gallerySelectBtn').textContent = 'Exit select';
    $('galleryRestoreSelectedBtn').hidden = true;
    rebuildCells();
  }

  function exitSelectMode() {
    state.selectMode = false;
    state.selected.clear();
    $('gallerySelectBtn').setAttribute('aria-pressed', 'false');
    $('gallerySelectBtn').textContent = 'Select';
    $('galleryRestoreSelectedBtn').hidden = true;
    rebuildCells();
  }

  function rebuildCells() {
    const timeline = $('galleryTimeline');
    const saved = state.items.slice();
    timeline.textContent = '';
    state.days.clear();
    state.items = [];
    appendItems(saved);
  }

  async function restoreSelected() {
    const ids = [...state.selected].map(Number);
    if (!ids.length) return;
    if (document.body.dataset.demo === 'true') {
      toast({ title: 'Demo mode is read-only', message: 'Restore is disabled for synthetic demo assets.', variant: 'warning' });
      exitSelectMode();
      return;
    }
    const button = $('galleryRestoreSelectedBtn');
    button.disabled = true;
    button.textContent = `Restoring ${ids.length}…`;
    let ok = 0;
    for (const id of ids) {
      const success = await restoreOne(id);
      if (success) ok += 1;
    }
    button.disabled = false;
    button.textContent = `Restore selected ${ids.length}`;
    toast({
      title: ok === ids.length ? 'All assets restored' : 'Partial restore',
      message: `${ok} of ${ids.length} assets queued for download.`,
      variant: ok === ids.length ? 'success' : 'warning',
    });
    exitSelectMode();
  }

  // ---------------------------------------------------------------------
  // Places view
  // ---------------------------------------------------------------------
  async function openPlaces() {
    state.placesOpen = true;
    $('galleryPlacesView').hidden = false;
    $('galleryTimeline').hidden = true;
    $('gallerySentinel').hidden = true;
    $('galleryPlacesBtn').setAttribute('aria-pressed', 'true');
    const grid = $('galleryPlacesGrid');
    grid.textContent = '';
    try {
      const payload = await api('/api/gallery/places?limit=300');
      const places = payload.places || [];
      for (const place of places) {
        const card = document.createElement('button');
        card.type = 'button';
        card.className = 'gallery-place-card';
        const cover = document.createElement('span');
        cover.className = 'gallery-place-card__cover';
        const img = document.createElement('img');
        img.alt = '';
        img.loading = 'lazy';
        if (place.cover_asset_id) {
          img.src = `/api/gallery/assets/${place.cover_asset_id}/thumb`;
        }
        cover.appendChild(img);
        const body = document.createElement('span');
        body.className = 'gallery-place-card__body';
        const name = document.createElement('span');
        name.className = 'gallery-place-card__name';
        name.textContent = place.label;
        const meta = document.createElement('span');
        meta.className = 'gallery-place-card__meta';
        meta.textContent = [place.country, place.region].filter(Boolean).join(' · ') || `${place.count} assets`;
        body.append(name, meta);
        const count = document.createElement('span');
        count.className = 'gallery-place-card__count';
        count.textContent = `${place.count}`;
        card.append(cover, body, count);
        card.addEventListener('click', () => {
          togglePlaces(false);
          setFilter('place', place.label);
          window.scrollTo({ top: 0, behavior: 'smooth' });
        });
        grid.appendChild(card);
      }
      if (!grid.children.length) {
        grid.innerHTML = '<p class="gallery-empty__sub">No places have been indexed yet.</p>';
      }
    } catch (error) {
      toast({ title: 'Places request failed', message: error.message, variant: 'warning' });
    }
  }

  function togglePlaces(open) {
    if (open === undefined) open = !state.placesOpen;
    state.placesOpen = open;
    $('galleryPlacesView').hidden = !open;
    $('galleryTimeline').hidden = open;
    $('gallerySentinel').hidden = open;
    $('galleryPlacesBtn').setAttribute('aria-pressed', open ? 'true' : 'false');
    if (open) openPlaces();
    else $('galleryPlacesGrid').textContent = '';
  }

  // ---------------------------------------------------------------------
  // Sentinels (infinite scroll)
  // ---------------------------------------------------------------------
  function setupSentinel() {
    const sentinel = $('gallerySentinel');
    if (!('IntersectionObserver' in window)) return;
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        if (!state.done && !state.loading && !state.placesOpen) loadTimeline(false);
      }
    }, { rootMargin: '900px 0px' });
    observer.observe(sentinel);
  }

  // ---------------------------------------------------------------------
  // Demo detection + init
  // ---------------------------------------------------------------------
  async function detectDemo() {
    try {
      const stats = await api('/api/gallery/stats');
      const mode = stats.demo;
      if (mode) {
        $('galleryDemoBadge').hidden = false;
        document.body.dataset.demo = 'true';
      }
      return stats;
    } catch {
      return null;
    }
  }

  function bindEvents() {
    document.querySelectorAll('[data-view-target]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (btn.dataset.viewTarget === 'gallery') showGallery();
        else showDashboard();
      });
    });

    const search = $('gallerySearchInput');
    search.addEventListener('input', onSearchInput);
    search.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') { search.blur(); hideSuggestions(); }
      if (event.key === 'Enter' && search.value.trim()) {
        event.preventDefault();
        hideSuggestions();
        setFilter('q', search.value.trim());
      }
    });
    search.addEventListener('focus', () => {
      if (search.value.trim()) onSearchInput();
    });
    document.addEventListener('click', (event) => {
      if (!event.target?.closest?.('.gallery-search-wrap')) hideSuggestions();
    });
    $('gallerySearchClearBtn').addEventListener('click', () => {
      search.value = '';
      onSearchInput();
      search.focus();
    });

    $('galleryFilterGroup').addEventListener('click', (event) => {
      const button = event.target?.closest?.('[data-gallery-kind]');
      if (!button) return;
      document.querySelectorAll('.gallery-filter').forEach((el) => {
        const active = el === button;
        el.classList.toggle('is-active', active);
        el.setAttribute('aria-pressed', active ? 'true' : 'false');
      });
      setFilter('kind', button.dataset.galleryKind);
    });

    const yearSelect = $('galleryHeatmapYear');
    yearSelect.addEventListener('change', () => loadHeatmap(yearSelect.value));

    $('galleryAllPlacesBtn').addEventListener('click', () => togglePlaces(true));
    $('galleryPlacesBackBtn').addEventListener('click', () => togglePlaces(false));
    $('galleryPlacesBtn').addEventListener('click', () => togglePlaces());

    $('gallerySelectBtn').addEventListener('click', () => {
      if (state.selectMode) exitSelectMode();
      else enterSelectMode();
    });
    $('galleryRestoreSelectedBtn').addEventListener('click', restoreSelected);
    $('galleryResetBtn').addEventListener('click', () => {
      for (const key of Object.keys(state.filters)) setFilter(key, '', { silent: true });
      state.filters = { kind: '' };
      renderChips();
      reloadTimeline();
    });

    // Lightbox restore/download actions
    $('galleryInfoRestore').addEventListener('click', async (event) => {
      const button = event.currentTarget;
      if (button.dataset.restorable !== 'true') return;
      button.disabled = true;
      button.textContent = 'Restoring…';
      try {
        await api(`/api/gallery/assets/${button.dataset.assetId}/restore`, { method: 'POST' });
        button.disabled = false;
        button.textContent = 'Restore';
        toast({ title: 'Restore started', message: 'Asset queued for on-demand download.', variant: 'success' });
      } catch (error) {
        button.disabled = false;
        button.textContent = 'Restore';
        toast({ title: 'Restore failed', message: error.message, variant: 'error' });
      }
    });
    $('galleryInfoDownload').addEventListener('click', (event) => {
      if (event.currentTarget.getAttribute('href') === '#') {
        event.preventDefault();
        toast({ title: 'Original not cached yet', message: 'Open the asset first to queue a Telegram fetch.', variant: 'warning' });
      }
    });
    $('galleryInfoMotion').addEventListener('click', () => {
      const item = LIGHTBOX.current || LIGHTBOX.currentItem();
      if (item && item.has_motion && item.motion_url) {
        const video = document.getElementById('galleryLbVideo');
        video.src = item.motion_url;
        video.hidden = false;
        document.getElementById('galleryLbImage').hidden = true;
        video.load();
        video.play().catch(() => {});
      }
    });

    // Restore toasts from lightbox setDetail
    window.addEventListener('message', () => {});
    document.addEventListener('keydown', (event) => {
      if (event.key === '/' && !$('galleryView').hidden && $('settingsModal').hidden &&
          $('galleryLightbox').hidden && !document.activeElement.matches('input, textarea, select, [contenteditable]')) {
        event.preventDefault();
        search.focus();
      }
    });
  }

  async function init() {
    dom.modal = $('galleryView');
    loader = new TL.LazyImageLoader();
    bindEvents();
    setupSentinel();
    await detectDemo();
    await refreshSidebar();
    CANCELLED = { cancelled: false };
    await loadTimeline(true);
  }

  document.addEventListener('DOMContentLoaded', init);
})();
