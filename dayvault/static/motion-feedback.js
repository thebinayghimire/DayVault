/**
 * DAYVAULT MOTION FEEDBACK
 * Component-level reactions that sit on top of server-driven DOM updates.
 */

(() => {
  'use strict';

  const motion = window.DayVaultMotion;
  if (!motion) return;

  function flashMetric(el) {
    if (!el || motion.isOff()) return;
    el.classList.remove('is-value-flash');
    void el.offsetWidth;
    el.classList.add('is-value-flash');
    window.setTimeout(() => el.classList.remove('is-value-flash'), 620);
  }

  function staggerRows(tbody) {
    if (!tbody) return;
    const rows = Array.from(tbody.querySelectorAll('tr'));
    rows.forEach((row, index) => {
      row.classList.remove('motion-row');
      if (motion.isReduced()) return;
      row.style.setProperty('--row-index', String(Math.min(index, 8)));
      row.classList.add('motion-row');
    });
  }

  function celebrate(card) {
    if (!card || motion.isReduced()) return;
    card.classList.remove('is-celebrating');
    void card.offsetWidth;
    card.classList.add('is-celebrating');
    window.setTimeout(() => card.classList.remove('is-celebrating'), 1800);
  }

  function bindMotionControl() {
    const group = document.getElementById('motionIntensityGroup');
    if (!group) return;

    const buttons = Array.from(group.querySelectorAll('[data-motion-intensity]'));

    const sync = () => {
      buttons.forEach((button, index) => {
        const active = button.dataset.motionIntensity === motion.preference;
        button.classList.toggle('is-active', active);
        button.setAttribute('aria-checked', String(active));
        if (active) group.style.setProperty('--active-index', String(index));
      });
    };

    buttons.forEach((button) => {
      button.addEventListener('click', () => {
        motion.setPreference(button.dataset.motionIntensity);
        sync();
      });
    });

    motion.on('preference', sync);
    sync();
  }

  function bindHealthFeedback() {
    const list = document.getElementById('healthList');
    if (!list) return;

    let frame = 0;
    const observer = new MutationObserver((mutations) => {
      if (frame) return;
      frame = window.requestAnimationFrame(() => {
        frame = 0;
        mutations.forEach((mutation) => {
          if (mutation.type !== 'attributes' || mutation.attributeName !== 'data-status') return;
          const badge = mutation.target.querySelector('.health-badge');
          if (!badge) return;
          badge.classList.remove('is-updating');
          void badge.offsetWidth;
          badge.classList.add('is-updating');
          window.setTimeout(() => badge.classList.remove('is-updating'), 560);
        });
      });
    });

    observer.observe(list, { attributes: true, attributeFilter: ['data-status'], subtree: true });
  }

  function bindStatusLabelFeedback() {
    ['engineStateLabel', 'connectionLabel'].forEach((id) => {
      const el = document.getElementById(id);
      if (!el) return;

      let frame = 0;
      const observer = new MutationObserver(() => {
        if (frame) return;
        frame = window.requestAnimationFrame(() => {
          frame = 0;
          el.classList.remove('is-label-swap');
          void el.offsetWidth;
          el.classList.add('is-label-swap');
          window.setTimeout(() => el.classList.remove('is-label-swap'), 360);
        });
      });

      observer.observe(el, { childList: true, characterData: true, subtree: true });
    });
  }

  function bindSessionCompletion() {
    const card = document.getElementById('sessionCompleteCard');
    if (!card) return;

    const observer = new MutationObserver(() => {
      if (!card.hidden) celebrate(card);
    });

    observer.observe(card, { attributes: true, attributeFilter: ['hidden'] });
  }

  function bindActivityFeedback() {
    const timeline = document.getElementById('activityTimeline');
    if (!timeline) return;

    const observer = new MutationObserver((mutations) => {
      mutations.forEach((mutation) => {
        mutation.addedNodes.forEach((node) => {
          if (!(node instanceof HTMLElement) || node.tagName !== 'LI') return;
          node.classList.add('is-arriving');
          window.setTimeout(() => node.classList.remove('is-arriving'), 420);
        });
      });
    });

    observer.observe(timeline, { childList: true });
  }

  motion.ready(() => {
    bindMotionControl();
    bindHealthFeedback();
    bindStatusLabelFeedback();
    bindSessionCompletion();
    bindActivityFeedback();
  });

  motion.feedback = {
    flashMetric,
    staggerRows,
    celebrate,
  };
})();
