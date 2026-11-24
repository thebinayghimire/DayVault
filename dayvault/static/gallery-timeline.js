/**
 * DAYVAULT GALLERY TIMELINE HELPERS
 * Pure DOM/date helpers shared by the gallery controller and lightbox.
 * No dependencies, no network, no inline styles from untrusted strings.
 */
(() => {
  'use strict';

  const MONTHS = [
    'January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December',
  ];
  const MONTHS_SHORT = MONTHS.map((month) => month.slice(0, 3));
  const WEEKDAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];

  function escapeHtml(value) {
    return String(value ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  function parts(dateKey) {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(dateKey || ''));
    if (!match) return null;
    return { year: Number(match[1]), month: Number(match[2]), day: Number(match[3]) };
  }

  function utcDate(dateKey) {
    const value = parts(dateKey);
    if (!value) return null;
    return new Date(Date.UTC(value.year, value.month - 1, value.day));
  }

  function formatDay(dateKey) {
    const date = utcDate(dateKey);
    if (!date) return String(dateKey || '');
    try {
      return new Intl.DateTimeFormat(undefined, {
        weekday: 'long', month: 'long', day: 'numeric', year: 'numeric', timeZone: 'UTC',
      }).format(date);
    } catch {
      return `${MONTHS[date.getUTCMonth()]} ${date.getUTCDate()}, ${date.getUTCFullYear()}`;
    }
  }

  function weekday(dateKey) {
    const date = utcDate(dateKey);
    return date ? WEEKDAYS[date.getUTCDay()] : '';
  }

  function formatShortDay(dateKey) {
    const value = parts(dateKey);
    return value ? `${MONTHS_SHORT[value.month - 1]} ${value.day}` : String(dateKey || '');
  }

  function formatLocalTime(iso) {
    const text = String(iso || '');
    const match = /T(\d{2}):(\d{2})/.exec(text);
    if (!match) return '';
    const hours = Number(match[1]);
    const minutes = match[2];
    const suffix = hours >= 12 ? 'PM' : 'AM';
    const display = hours % 12 || 12;
    return `${display}:${minutes} ${suffix}`;
  }

  function formatDuration(seconds) {
    const value = Number(seconds);
    if (!Number.isFinite(value) || value <= 0) return '';
    const total = Math.round(value);
    const minutes = Math.floor(total / 60);
    const rest = total % 60;
    return `${minutes}:${String(rest).padStart(2, '0')}`;
  }

  function groupByDay(items) {
    const groups = new Map();
    for (const item of items) {
      const key = item.date || 'unknown';
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(item);
    }
    return groups;
  }

  function groupByYearMonth(days) {
    const years = new Map();
    for (const day of days || []) {
      const value = parts(day.date);
      if (!value) continue;
      if (!years.has(value.year)) years.set(value.year, new Map());
      const months = years.get(value.year);
      months.set(value.month, (months.get(value.month) || 0) + Number(day.count || 0));
    }
    return years;
  }

  class LazyImageLoader {
    constructor(rootMargin = '700px 0px') {
      this.load = this.load.bind(this);
      this.observer = 'IntersectionObserver' in window
        ? new IntersectionObserver((entries) => {
            for (const entry of entries) {
              if (!entry.isIntersecting) continue;
              this.observer.unobserve(entry.target);
              this.load(entry.target);
            }
          }, { rootMargin })
        : null;
    }

    observe(image) {
      if (!image) return;
      if (!this.observer) {
        this.load(image);
        return;
      }
      this.observer.observe(image);
    }

    load(image) {
      const source = image.dataset.src;
      if (!source || image.dataset.loaded === 'true') return;
      image.dataset.loaded = 'true';
      image.addEventListener('load', () => {
        image.classList.add('is-loaded');
        const cell = image.closest('.gallery-cell');
        if (cell) cell.removeAttribute('data-loading');
      }, { once: true });
      image.addEventListener('error', () => {
        image.removeAttribute('src');
        const cell = image.closest('.gallery-cell');
        if (cell) cell.dataset.noThumb = 'true';
      }, { once: true });
      image.src = source;
    }

    disconnect() {
      if (this.observer) this.observer.disconnect();
    }
  }

  function placeholderColor(asset) {
    const colors = Array.isArray(asset && asset.placeholder) ? asset.placeholder : [];
    return colors.length ? colors[0] : '#232733';
  }

  function createCell(asset, options = {}) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'gallery-cell';
    button.dataset.assetId = String(asset.id);
    button.style.setProperty('--cell-color', placeholderColor(asset));
    button.setAttribute('aria-label', `${asset.filename || 'Photo'}, ${formatDay(asset.date)}`);
    if (options.selectMode) button.classList.add('gallery-cell--selectable');
    if (asset.favorite) button.classList.add('is-favorite');

    const image = document.createElement('img');
    image.alt = asset.filename || '';
    image.loading = 'lazy';
    image.decoding = 'async';
    image.dataset.src = asset.thumb_url || '';
    button.appendChild(image);

    const shimmer = document.createElement('span');
    shimmer.className = 'gallery-cell__shimmer';
    shimmer.setAttribute('aria-hidden', 'true');
    button.appendChild(shimmer);

    const top = document.createElement('span');
    top.className = 'gallery-cell__top';
    const kind = asset.kind || asset.media_type;
    if (kind === 'video') {
      const badge = document.createElement('span');
      badge.className = 'gallery-cell__badge';
      const duration = formatDuration(asset.duration_s);
      badge.textContent = duration ? `▶ ${duration}` : '▶ Video';
      top.appendChild(badge);
    } else if (kind === 'live' || asset.is_live) {
      const badge = document.createElement('span');
      badge.className = 'gallery-cell__badge';
      badge.textContent = '◉ Live';
      top.appendChild(badge);
    }
    if (asset.favorite) {
      const favorite = document.createElement('span');
      favorite.className = 'gallery-cell__badge gallery-cell__fav';
      favorite.textContent = '♥';
      favorite.title = 'Favorite';
      top.appendChild(favorite);
    }
    if (options.selectMode) {
      const select = document.createElement('span');
      select.className = 'gallery-cell__select';
      select.setAttribute('aria-hidden', 'true');
      select.textContent = '✓';
      top.appendChild(select);
      button.setAttribute('aria-pressed', options.selected ? 'true' : 'false');
      if (options.selected) button.classList.add('is-selected');
    }
    button.appendChild(top);

    const bottom = document.createElement('span');
    bottom.className = 'gallery-cell__bottom';
    const time = document.createElement('span');
    time.className = 'gallery-cell__time';
    time.textContent = formatLocalTime(asset.taken_at_local);
    bottom.appendChild(time);
    if (asset.place_name || asset.city) {
      const place = document.createElement('span');
      place.textContent = asset.place_name || asset.city;
      bottom.appendChild(place);
    }
    button.appendChild(bottom);
    return { button, image };
  }

  function renderHeatmap(container, days, year, options = {}) {
    if (!container) return;
    container.textContent = '';
    const values = days || {};
    const max = Math.max(1, ...Object.values(values).map(Number));
    const first = new Date(Date.UTC(year, 0, 1));
    const last = new Date(Date.UTC(year, 11, 31));
    const startPad = first.getUTCDay();
    for (let index = 0; index < startPad; index += 1) {
      const pad = document.createElement('span');
      pad.className = 'gallery-heatmap__day';
      pad.dataset.empty = 'true';
      container.appendChild(pad);
    }
    for (let time = first.getTime(); time <= last.getTime(); time += 86400000) {
      const date = new Date(time);
      const key = `${date.getUTCFullYear()}-${String(date.getUTCMonth() + 1).padStart(2, '0')}-${String(date.getUTCDate()).padStart(2, '0')}`;
      const count = Number(values[key] || 0);
      const cell = document.createElement('button');
      cell.type = 'button';
      cell.className = 'gallery-heatmap__day';
      cell.dataset.date = key;
      cell.dataset.level = count ? String(Math.max(1, Math.min(4, Math.ceil((count / max) * 4)))) : '0';
      cell.title = `${formatDay(key)} · ${count} ${count === 1 ? 'asset' : 'assets'}`;
      cell.setAttribute('aria-label', cell.title);
      if (options.onDay) cell.addEventListener('click', () => options.onDay(key));
      container.appendChild(cell);
    }
    while (container.children.length % 7 !== 0) {
      const pad = document.createElement('span');
      pad.className = 'gallery-heatmap__day';
      pad.dataset.empty = 'true';
      container.appendChild(pad);
    }
  }

  window.DayVaultTimeline = {
    MONTHS,
    MONTHS_SHORT,
    escapeHtml,
    formatDay,
    weekday,
    formatShortDay,
    formatLocalTime,
    formatDuration,
    groupByDay,
    groupByYearMonth,
    placeholderColor,
    createCell,
    renderHeatmap,
    LazyImageLoader,
    parts,
  };
})();
