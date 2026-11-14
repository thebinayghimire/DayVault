/**
 * DAYVAULT MOTION SCROLL
 * Reading-progress hairline, header elevation, entrance reveals, ambient parallax.
 */

(() => {
  'use strict';

  const motion = window.DayVaultMotion;
  if (!motion) return;

  const REVEAL_TARGETS = [
    '.metrics-grid > .metric-card',
    '.sync-deck > *',
    '.pipeline-stepper',
    '.Middle-split-grid > .panel-card',
    '.ledger-panel',
  ].join(',');

  function initScrollProgress() {
    const progress = document.getElementById('scrollProgress');
    const bar = document.getElementById('scrollProgressBar');
    if (!progress || !bar) return;

    let ticking = false;
    let headerState = null;
    const header = document.getElementById('appHeader');

    const update = () => {
      ticking = false;
      const doc = document.documentElement;
      const scrollTop = window.scrollY || doc.scrollTop || 0;
      const max = doc.scrollHeight - window.innerHeight;
      const value = max > 0 ? motion.clamp(scrollTop / max, 0, 1) : 0;

      doc.style.setProperty('--scroll-progress', value.toFixed(4));
      progress.classList.toggle('is-active', value > 0.002);

      const scrolled = scrollTop > 8;
      if (header && scrolled !== headerState) {
        headerState = scrolled;
        header.classList.toggle('is-scrolled', scrolled);
      }

      const ambientScroll = `${Math.min(scrollTop, 720) * -0.018}px`;
      doc.style.setProperty('--ambient-scroll', ambientScroll);
    };

    window.addEventListener(
      'scroll',
      () => {
        if (ticking) return;
        ticking = true;
        window.requestAnimationFrame(update);
      },
      { passive: true }
    );

    window.addEventListener('resize', update, { passive: true });
    update();
    motion.scroll = { ownsHeaderScroll: true };
  }

  function initAmbientPointer() {
    const ambient = document.querySelector('.ambient-canvas');
    if (!ambient) return;

    let pending = false;
    let pointerX = 0;
    let pointerY = 0;

    window.addEventListener(
      'pointermove',
      (event) => {
        if (motion.isReduced() || event.pointerType === 'touch') return;
        pointerX = event.clientX / Math.max(1, window.innerWidth) - 0.5;
        pointerY = event.clientY / Math.max(1, window.innerHeight) - 0.5;
        if (pending) return;
        pending = true;

        window.requestAnimationFrame(() => {
          pending = false;
          const root = document.documentElement;
          root.style.setProperty('--ambient-x', `${(pointerX * 18).toFixed(2)}px`);
          root.style.setProperty('--ambient-y', `${(pointerY * 12).toFixed(2)}px`);
        });
      },
      { passive: true }
    );
  }

  function revealAllPending() {
    document.querySelectorAll('[data-reveal].is-pending:not(.is-revealed)').forEach((el) => {
      el.classList.add('is-revealed');
    });
  }

  function initReveals() {
    const targets = Array.from(document.querySelectorAll(REVEAL_TARGETS));
    if (!targets.length) return;

    if (!('IntersectionObserver' in window) || motion.isOff()) {
      targets.forEach((el) => el.classList.add('is-revealed'));
      return;
    }

    const counters = new WeakMap();
    const viewportLimit = window.innerHeight * 0.94;

    const observer = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (!entry.isIntersecting) return;
          entry.target.classList.add('is-revealed');
          observer.unobserve(entry.target);
        });
      },
      { rootMargin: '0px 0px -8% 0px', threshold: 0.05 }
    );

    targets.forEach((el) => {
      if (el.closest('[hidden]')) return;

      const parent = el.parentElement;
      if (parent) {
        const order = counters.get(parent) || 0;
        counters.set(parent, order + 1);
        el.style.setProperty('--reveal-order', String(Math.min(order, 7)));
      }

      const rect = el.getBoundingClientRect();
      const belowFold = rect.top > viewportLimit;
      const tallElement = rect.height > window.innerHeight * 0.9;
      if (!belowFold && !tallElement) return;

      el.setAttribute('data-reveal', '');
      el.classList.add('is-pending');
      observer.observe(el);
    });

    motion.on('preference', (next) => {
      if (next !== 'full') revealAllPending();
    });
  }

  function initHeroSplit() {
    document.querySelectorAll('[data-split="words"], .hero-title').forEach((el) => {
      if (el.dataset.motionSplit === 'true') return;
      motion.splitText(el);
    });
  }

  motion.ready(() => {
    initScrollProgress();
    initAmbientPointer();
    initReveals();
    initHeroSplit();
  });
})();
