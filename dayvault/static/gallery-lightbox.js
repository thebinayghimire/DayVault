/**
 * DAYVAULT GALLERY LIGHTBOX
 * Keyboard / swipe / touch zoom controller with an animated info panel.
 * Exposes window.DayVaultLightbox for the gallery controller.
 */
(() => {
  'use strict';

  const TL = window.DayVaultTimeline;
  if (!TL) return;

  const EXIF_LABELS = {
    camera: 'Camera', lens: 'Lens', iso: 'ISO', aperture: 'Aperture',
    shutter: 'Shutter', focal_mm: 'Focal length', width: 'Width',
    height: 'Height', duration_s: 'Duration', size_bytes: 'File size',
    format: 'Format', meta_source: 'Metadata source', uploaded_at: 'Uploaded',
  };

  class Lightbox {
    constructor() {
      this.root = document.getElementById('galleryLightbox');
      this.image = document.getElementById('galleryLbImage');
      this.video = document.getElementById('galleryLbVideo');
      this.stage = document.querySelector('.gallery-lightbox__stage');
      this.info = document.getElementById('galleryLbInfo');
      this.error = document.getElementById('galleryLbError');
      this.spinner = document.getElementById('galleryLbSpinner');
      this.placeholder = document.getElementById('galleryLbPlaceholder');
      this.infoTitle = document.getElementById('galleryInfoTitle');
      this.infoDate = document.getElementById('galleryInfoDate');
      this.infoGrid = document.getElementById('galleryInfoGrid');
      this.infoPlaceSection = document.getElementById('galleryInfoPlaceSection');
      this.infoPlace = document.getElementById('galleryInfoPlace');
      this.infoMapLink = document.getElementById('galleryInfoMapLink');
      this.infoTagsSection = document.getElementById('galleryInfoTagsSection');
      this.infoTags = document.getElementById('galleryInfoTags');
      this.infoDownload = document.getElementById('galleryInfoDownload');
      this.infoRestore = document.getElementById('galleryInfoRestore');
      this.infoMotion = document.getElementById('galleryInfoMotion');
      this.infoNote = document.getElementById('galleryInfoNote');

      this.items = [];
      this.index = 0;
      this.hooks = {};
      this.current = null;      // detail payload when loaded
      this.zoom = 1;
      this.dragging = null;
      this.lock = false;        // prevent nav during transition
      this.currentUrl = '';
      this.fetchState = null;   // queued | fetching | flood | success | error
      this.fetchTick = 0;

      this.bind();
    }

    // ---- public API ----------------------------------------------------
    open(items, index, hooks = {}) {
      this.items = Array.isArray(items) ? items : [];
      this.index = Math.max(0, Math.min(this.items.length - 1, Number(index) || 0));
      this.hooks = hooks;
      this.zoom = 1;
      this.root.hidden = false;
      this.root.setAttribute('data-info', 'false');
      document.body.classList.add('gallery-lightbox-open');
      this.render();
    }

    close() {
      this.root.hidden = true;
      this.root.setAttribute('data-info', 'false');
      document.body.classList.remove('gallery-lightbox-open');
      this.stage.classList.remove('is-dragging');
      this.stopMedia();
      this.current = null;
      if (this.hooks.onClose) this.hooks.onClose();
    }

    refreshItems() {
      this.syncCounter();
      this.updateNavButtons();
    }

    setMediaState(state) {
      this.fetchState = state ? state.state : null;
      const item = this.currentItem();
      const busy = state && ['queued', 'fetching', 'flood'].includes(state.state);
      if (busy) {
        this.spinner.hidden = false;
        this.error.hidden = true;
        const pct = state.percent;
        this.spinner.setAttribute(
          'aria-label',
          pct != null ? `Fetching from Telegram ${pct}%` : 'Fetching from Telegram'
        );
        return;
      }
      this.spinner.hidden = true;
      if (this.fetchState === 'success') {
        this.error.hidden = true;
        // Re-request the preview now that the original bytes are cached.
        if (this.image.hidden) {
          const url = item ? (item.preview_url || item.thumb_url || '') : '';
          if (url) {
            this.image.src = `${url}${url.indexOf('?') >= 0 ? '&' : '?'}t=${this.fetchTick++}`;
            this.image.hidden = false;
          }
        } else {
          const url = this.image.getAttribute('src');
          if (url) this.image.src = `${url}${url.indexOf('?') >= 0 ? '&' : '?'}t=${this.fetchTick++}`;
        }
        this.setRestoreState('', 'idle');
      } else if (this.fetchState === 'error') {
        this.error.textContent = (state && state.error) || 'Could not fetch this asset from Telegram.';
        this.error.hidden = false;
      }
    }

    showInfo() {
      this.root.setAttribute('data-info', this.root.getAttribute('data-info') === 'true' ? 'false' : 'true');
      if (this.root.getAttribute('data-info') === 'true' && this.current === null && this.hooks.onNeedDetail) {
        this.hooks.onNeedDetail(this.currentItem());
      }
    }

    setDetail(detail) {
      if (!detail) return;
      this.current = detail;
      if (detail.media_state) this.fetchState = detail.media_state.state;
      this.renderInfo();
      this.updateNavButtons();
    }

    setRestoreState(text, tone = 'idle') {
      this.infoNote.textContent = text || '';
      this.infoNote.style.color = tone === 'error' ? '#ff8a83' : tone === 'ok' ? 'var(--color-success)' : '';
      if (tone !== 'idle') {
        this.infoRestore.disabled = tone === 'busy';
        this.infoRestore.textContent = tone === 'busy' ? 'Restoring…' : 'Restore';
      }
    }

    // ---- navigation ----------------------------------------------------
    currentItem() {
      return this.items[this.index] || null;
    }

    prev() {
      if (this.index <= 0 || this.lock) return;
      this.goTo(this.index - 1, -1);
    }

    next() {
      if (this.lock) return;
      if (this.index >= this.items.length - 1) {
        if (this.hooks.onNeedMore) this.hooks.onNeedMore();
        return;
      }
      this.goTo(this.index + 1, 1);
    }

    goTo(target, direction) {
      if (target < 0 || target >= this.items.length) return;
      this.lock = true;
      this.index = target;
      this.stopMedia();
      this.zoom = 1;
      this.render();
      setTimeout(() => { this.lock = false; }, 180);
      if (this.hooks.onIndexChange) this.hooks.onIndexChange(target, direction);
      if (this.index >= this.items.length - 3 && this.hooks.onNeedMore) {
        this.hooks.onNeedMore();
      }
    }

    // ---- rendering -----------------------------------------------------
    render() {
      const item = this.currentItem();
      this.error.hidden = true;
      this.spinner.hidden = false;
      this.image.hidden = true;
      this.video.hidden = true;
      const colors = Array.isArray(item && item.placeholder) ? item.placeholder : [];
      const color = colors.length ? colors[0] : '#232733';
      this.placeholder.style.setProperty('--lb-color', color);
      this.placeholder.hidden = false;

      const label = item ? `${item.id}` : '';
      document.getElementById('galleryLbTitle').textContent = item ? (item.filename || 'Asset') : '—';
      document.getElementById('galleryLbDate').textContent = item && item.taken_at_local ? TL.formatLocalTime(item.taken_at_local) : '';
      document.getElementById('galleryLbCounter').textContent = item ? `${this.index + 1} / ${this.items.length}` : '';
      if (item) document.getElementById('galleryLbTitle').dataset.assetId = label;

      const kind = item ? (item.kind || item.media_type) : 'photo';
      if (kind === 'video') {
        this.video.src = item.preview_url || '';
        this.video.hidden = false;
        this.video.load();
        this.spinner.hidden = true;
        this.placeholder.hidden = true;
      } else {
        const url = item.preview_url || item.thumb_url || '';
        this.image.src = url;
        this.currentUrl = url;
        this.image.onload = () => {
          this.image.classList.add('is-loaded');
          this.image.hidden = false;
          this.spinner.hidden = true;
          this.placeholder.hidden = true;
        };
        this.image.onerror = () => {
          this.image.classList.remove('is-loaded');
          this.spinner.hidden = true;
          this.buildErrorMessage(item);
        };
      }
      this.current = null;
      this.renderInfo();
      this.syncCounter();
      this.updateNavButtons();
      this.image.className = '';
    }

    restart() {
      if (this.video) {
        try { this.video.play(); } catch { /* autoplay blocked */ }
      }
    }

    stopMedia() {
      this.currentUrl = '';
      if (this.image) { this.image.onload = null; this.image.onerror = null; }
      if (this.video) { this.video.pause(); this.video.removeAttribute('src'); this.video.load(); }
    }

    buildErrorMessage(item) {
      const canFetch = Boolean(
        item && item.telegram_fetchable && typeof this.hooks.onFetch === 'function'
      );
      const text = canFetch
        ? 'This file is stored on Telegram. Fetch it on demand to preview.'
        : 'This preview is not available locally yet.';
      this.error.textContent = '';
      const label = document.createElement('span');
      label.textContent = text;
      this.error.appendChild(label);
      if (canFetch) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn btn--ghost btn--sm gallery-lb-fetch-btn';
        button.textContent = 'Fetch from Telegram';
        button.addEventListener('click', () => this.hooks.onFetch(item));
        this.error.appendChild(button);
      }
      this.error.hidden = false;
    }

    syncCounter() {
      const counter = document.getElementById('galleryLbCounter');
      if (counter) counter.textContent = `${this.index + 1} / ${this.items.length}`;
    }

    updateNavButtons() {
      const prev = document.getElementById('galleryLbPrev');
      const next = document.getElementById('galleryLbNext');
      if (prev) prev.disabled = this.index <= 0;
      if (next) {
        next.disabled = this.index >= this.items.length - 1 && !this.hooks.onNeedMore;
      }
    }

    // ---- info panel ----------------------------------------------------
    renderInfo() {
      const item = this.current || this.currentItem();
      if (!item) return;
      if (this.root.getAttribute('data-info') !== 'true') return;
      this.infoTitle.textContent = item.filename || 'Asset';
      this.infoDate.textContent = item.taken_at_local ? `${TL.formatDay(item.date)} · ${TL.formatLocalTime(item.taken_at_local)}` : (item.date || '');
      this.infoGrid.textContent = '';

      const rows = [
        ['Type', item.kind === 'video' ? 'Video' : item.kind === 'live' ? 'Live Photo' : 'Photo'],
        ['Place or address', item.place_name || item.city || item.region || item.country || '—'],
        ['Camera', item.camera || '—'],
        ['Lens', item.lens || '—'],
        ['ISO', item.iso != null ? String(item.iso) : '—'],
        ['Aperture', item.aperture ? `ƒ/${item.aperture}` : '—'],
        ['Shutter', item.shutter ? `${item.shutter}s` : '—'],
        ['Focal length', item.focal_mm ? `${item.focal_mm} mm` : '—'],
        ['Dimensions', item.width && item.height ? `${item.width} × ${item.height}` : '—'],
        ['Duration', item.duration_s ? TL.formatDuration(item.duration_s) : '—'],
        ['Size', item.size_bytes ? formatBytes(item.size_bytes) : '—'],
        ['Format', item.format || '—'],
        ['Favorite', item.favorite ? 'Yes' : 'No'],
        ['Uploaded', item.uploaded_at ? shortDatetime(item.uploaded_at) : '—'],
      ];
      for (const [label, value] of rows) {
        const div = document.createElement('div');
        const dt = document.createElement('dt');
        dt.textContent = label;
        const dd = document.createElement('dd');
        dd.textContent = value;
        div.append(dt, dd);
        this.infoGrid.appendChild(div);
      }

      if (item.has_location && (item.lat != null) && (item.lon != null)) {
        this.infoPlaceSection.hidden = false;
        this.infoPlace.textContent = [item.place_name, item.city, item.region, item.country].filter(Boolean).join(', ') || `${item.lat.toFixed(5)}, ${item.lon.toFixed(5)}`;
        this.infoMapLink.href = `https://maps.apple.com/?q=${encodeURIComponent(`${item.lat},${item.lon}`)}&ll=${encodeURIComponent(`${item.lat},${item.lon}`)}&z=16`;
      } else {
        this.infoPlaceSection.hidden = true;
      }

      const tags = item.tags || [];
      const tagGroups = [
        ['People', tags.filter((tag) => tag.kind === 'person').map((tag) => tag.value)],
        ['Labels', tags.filter((tag) => tag.kind === 'label').map((tag) => tag.value)],
        ['Albums', tags.filter((tag) => tag.kind === 'album').map((tag) => tag.value)],
      ].filter(([, values]) => values.length);
      if (tagGroups.length) {
        this.infoTagsSection.hidden = false;
        this.infoTags.textContent = '';
        for (const [groupName, values] of tagGroups) {
          const label = document.createElement('div');
          label.textContent = groupName;
          label.className = 'gallery-info__group-label';
          this.infoTags.appendChild(label);
          const wrap = document.createElement('div');
          wrap.className = 'gallery-info__tag-row';
          for (const value of values) {
            const chip = document.createElement('span');
            chip.className = 'gallery-info__tag';
            chip.textContent = value;
            wrap.appendChild(chip);
          }
          this.infoTags.appendChild(wrap);
        }
      } else {
        this.infoTagsSection.hidden = true;
      }

      this.infoDownload.href = item.original_url || '#';
      this.infoDownload.dataset.download = 'original';
      this.infoNote.textContent = '';
      if (item.has_motion && item.motion_url) {
        this.infoMotion.hidden = false;
      } else {
        this.infoMotion.hidden = true;
      }
      const demo = document.body.dataset.demo === 'true';
      this.infoRestore.dataset.assetId = String(item.id);
      this.infoRestore.dataset.restorable = item.restoreable && !demo ? 'true' : 'false';
      this.infoRestore.disabled = !item.restoreable || demo;
      this.infoRestore.textContent = demo ? 'Demo — no restore' : 'Restore';
    }

    // ---- zoom ----------------------------------------------------------
    setZoom(next, cursor) {
      this.zoom = Math.max(1, Math.min(6, Number(next) || 1));
      const target = this.image.classList.contains('is-loaded') ? this.image : this.video;
      target.style.transform = this.zoom > 1 ? `scale(${this.zoom})` : '';
      target.style.cursor = this.zoom > 1 ? 'zoom-out' : 'zoom-in';
    }

    toggleZoom(cursor) {
      if (this.zoom > 1) this.setZoom(1);
      else this.setZoom(2.5, cursor);
    }

    // ---- events --------------------------------------------------------
    bind() {
      const root = this.root;
      root.querySelector('[data-lightbox-close]').addEventListener('click', () => this.close());
      document.getElementById('galleryLbCloseBtn').addEventListener('click', () => this.close());
      document.getElementById('galleryLbPrev').addEventListener('click', () => this.prev());
      document.getElementById('galleryLbNext').addEventListener('click', () => this.next());
      document.getElementById('galleryLbInfoBtn').addEventListener('click', () => this.showInfo());

      document.addEventListener('keydown', (event) => {
        if (this.root.hidden) return;
        switch (event.key) {
          case 'Escape': this.close(); break;
          case 'ArrowLeft': event.preventDefault(); this.prev(); break;
          case 'ArrowRight': event.preventDefault(); this.next(); break;
          case 'i': case 'I': this.showInfo(); break;
          case '+': case '=': this.setZoom(this.zoom + 0.5); break;
          case '-': case '_': this.setZoom(this.zoom - 0.5); break;
          case '0': this.setZoom(1); break;
          case ' ': if (this.video && !this.video.hidden) { event.preventDefault(); this.video.paused ? this.video.play() : this.video.pause(); } break;
        }
      });

      this.stage.addEventListener('dblclick', (event) => this.toggleZoom(event));
      this.stage.addEventListener('wheel', (event) => {
        if (this.root.hidden) return;
        event.preventDefault();
        this.setZoom(this.zoom + (event.deltaY > 0 ? -0.4 : 0.4));
      }, { passive: false });

      this.stage.addEventListener('pointerdown', (event) => {
        if (this.zoom <= 1) return;
        this.dragging = { x: event.clientX, y: event.clientY, dx: 0, dy: 0 };
        this.stage.classList.add('is-dragging');
        this.stage.setPointerCapture(event.pointerId);
      });
      this.stage.addEventListener('pointermove', (event) => {
        if (!this.dragging) return;
        this.dragging.dx = event.clientX - this.dragging.x;
        this.dragging.dy = event.clientY - this.dragging.y;
        const target = this.image.classList.contains('is-loaded') ? this.image : this.video;
        target.style.translate = `${this.dragging.dx}px ${this.dragging.dy}px`;
      });
      const endDrag = (event) => {
        if (!this.dragging) return;
        this.stage.classList.remove('is-dragging');
        this.dragging = null;
        const target = this.image.classList.contains('is-loaded') ? this.image : this.video;
        target.style.translate = '';
      };
      this.stage.addEventListener('pointerup', endDrag);
      this.stage.addEventListener('pointercancel', endDrag);

      let touchStart = null;
      this.stage.addEventListener('touchstart', (event) => {
        touchStart = { x: event.touches[0].clientX, y: event.touches[0].clientY, t: Date.now() };
      }, { passive: true });
      this.stage.addEventListener('touchend', (event) => {
        if (!touchStart || this.zoom > 1) { touchStart = null; return; }
        const dx = event.changedTouches[0].clientX - touchStart.x;
        const dy = event.changedTouches[0].clientY - touchStart.y;
        const dt = Date.now() - touchStart.t;
        touchStart = null;
        if (Math.abs(dx) < 36 || dt > 700) return;
        if (Math.abs(dx) > Math.abs(dy)) {
          if (dx < 0) this.next(); else this.prev();
        }
      }, { passive: true });
    }
  }

  function formatBytes(bytes) {
    const value = Number(bytes);
    if (!Number.isFinite(value) || value <= 0) return '—';
    if (value >= 1048576) return `${(value / 1048576).toFixed(1)} MB`;
    if (value >= 1024) return `${(value / 1024).toFixed(0)} KB`;
    return `${value} B`;
  }

  function shortDatetime(iso) {
    const text = String(iso || '');
    const match = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/.exec(text);
    if (!match) return text;
    return `${match[1]}-${match[2]}-${match[3]} ${match[4]}:${match[5]}`;
  }

  window.DayVaultLightbox = new Lightbox();
})();
