/**
 * DAYVAULT MOTION ENGINE
 * Central preference, timing, text-splitting and event core for the motion system.
 * Vanilla JS, no dependencies.
 */

(() => {
  'use strict';

  if (window.DayVaultMotion) return;

  const root = document.documentElement;
  const reduceQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
  const hoverQuery = window.matchMedia('(hover: hover) and (pointer: fine)');
  const coerceQuery = window.matchMedia('(pointer: coarse)');
  const STORAGE_KEY = 'dayvault.motion';
  const FALLBACK_MS = {
    instant: 90,
    fast: 150,
    base: 240,
    medium: 380,
    slow: 560,
    enter: 720,
    exit: 220,
  };

  const subscribers = new Map();
  const readyQueue = [];
  let readyFlushed = false;
  let preference = 'full';

  function emit(name, detail) {
    document.dispatchEvent(new CustomEvent(`motion:${name}`, { detail }));
    const set = subscribers.get(name);
    if (!set) return;
    set.forEach((fn) => {
      try {
        fn(detail);
      } catch {
        /* a listener must never break the engine */
      }
    });
  }

  function safely(fn) {
    try {
      fn();
    } catch {
      /* keep independent modules alive */
    }
  }

  function readStoredPreference() {
    try {
      const stored = window.localStorage.getItem(STORAGE_KEY);
      if (stored === 'full' || stored === 'reduced' || stored === 'off') return stored;
    } catch {
      /* private mode */
    }
    return reduceQuery.matches ? 'reduced' : 'full';
  }

  function applyPreference() {
    const scale = preference === 'full' ? '1' : preference === 'reduced' ? '0.75' : '0.001';
    const intensity = preference === 'full' ? '1' : preference === 'reduced' ? '0.35' : '0';
    root.dataset.motion = preference;
    root.style.setProperty('--motion-time-scale', scale);
    root.style.setProperty('--motion-intensity', intensity);
    root.classList.toggle('motion-reduced', preference !== 'full');
    root.classList.toggle('motion-off', preference === 'off');
  }

  function readDuration(name) {
    const value = getComputedStyle(root).getPropertyValue(`--motion-duration-${name}`).trim();
    const parsed = parseFloat(value);
    if (Number.isFinite(parsed)) {
      if (value.endsWith('ms')) return parsed;
      if (value.endsWith('s')) return parsed * 1000;
    }
    return FALLBACK_MS[name] ?? FALLBACK_MS.base;
  }

  function splitText(el) {
    if (!el || el.dataset.motionSplit === 'true') return;
    const text = (el.textContent || '').replace(/\s+/g, ' ').trim();
    if (!text) return;

    const words = text.split(' ');
    const fragment = document.createDocumentFragment();

    el.setAttribute('aria-label', text);

    words.forEach((word, index) => {
      const outer = document.createElement('span');
      outer.className = 'motion-word';
      outer.setAttribute('aria-hidden', 'true');

      const inner = document.createElement('span');
      inner.className = 'motion-word__inner';
      inner.textContent = word;
      inner.style.setProperty('--word-index', String(index));

      outer.appendChild(inner);
      fragment.appendChild(outer);
      if (index < words.length - 1) fragment.appendChild(document.createTextNode(' '));
    });

    el.textContent = '';
    el.appendChild(fragment);
    el.dataset.motionSplit = 'true';
    el.classList.add('is-split');
  }

  const motion = {
    version: '1.0.0',

    get preference() {
      return preference;
    },

    isReduced() {
      return preference !== 'full';
    },

    isOff() {
      return preference === 'off';
    },

    canHover() {
      return hoverQuery.matches && !coerceQuery.matches;
    },

    duration(name = 'base') {
      return readDuration(name);
    },

    setPreference(next, options = {}) {
      if (!['full', 'reduced', 'off'].includes(next) || next === preference) return preference;
      preference = next;
      applyPreference();
      if (options.persist !== false) {
        try {
          window.localStorage.setItem(STORAGE_KEY, next);
        } catch {
          /* ignore storage failures */
        }
      }
      emit('preference', preference);
      return preference;
    },

    on(name, fn) {
      if (typeof fn !== 'function') return () => {};
      if (!subscribers.has(name)) subscribers.set(name, new Set());
      subscribers.get(name).add(fn);
      return () => subscribers.get(name)?.delete(fn);
    },

    emit,

    ready(fn) {
      if (typeof fn !== 'function') return;
      if (readyFlushed) safely(fn);
      else readyQueue.push(fn);
    },

    splitText,

    raf(fn) {
      return window.requestAnimationFrame(fn);
    },

    clamp(value, min, max) {
      return Math.min(max, Math.max(min, value));
    },

    lerp(from, to, amount) {
      return from + (to - from) * amount;
    },
  };

  preference = readStoredPreference();
  applyPreference();
  window.DayVaultMotion = motion;

  /* Follow the OS when the person has not made an explicit choice. */
  const onSystemPreferenceChange = () => {
    let stored = null;
    try {
      stored = window.localStorage.getItem(STORAGE_KEY);
    } catch {
      /* ignore */
    }
    if (stored) return;
    const next = reduceQuery.matches ? 'reduced' : 'full';
    if (next === preference) return;
    preference = next;
    applyPreference();
    emit('preference', preference);
  };

  if (typeof reduceQuery.addEventListener === 'function') {
    reduceQuery.addEventListener('change', onSystemPreferenceChange);
  } else if (typeof reduceQuery.addListener === 'function') {
    reduceQuery.addListener(onSystemPreferenceChange);
  }

  readyFlushed = true;
  readyQueue.splice(0).forEach(safely);
  emit('engine-ready', motion);
})();
