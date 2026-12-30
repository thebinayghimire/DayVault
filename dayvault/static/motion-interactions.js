/**
 * DAYVAULT MOTION INTERACTIONS
 * Native press physics, pointer light, tilt, magnetism and control keyboards.
 */

(() => {
  'use strict';

  const motion = window.DayVaultMotion;
  if (!motion) return;

  const PRESSABLE = [
    '.btn',
    '.btn-sync-signature',
    '.icon-btn',
    '.header-settings-btn',
    '.segmented-pill__option',
    '.settings-nav__item',
    '.copy-inline-btn',
    '.copy-chip',
    '.btn--chip',
    '.btn--pagination',
  ].join(',');

  const RIPPLE = [
    '.btn',
    '.btn-sync-signature',
    '.icon-btn',
    '.header-settings-btn',
    '.segmented-pill__option',
    '.settings-nav__item',
    '.copy-inline-btn',
    '.copy-chip',
    '.btn--pagination',
  ].join(',');

  const pressTimers = new WeakMap();

  function spawnRipple(el, event) {
    if (motion.isReduced() || !el) return;
    const rect = el.getBoundingClientRect();
    if (!rect.width || !rect.height) return;

    const size = Math.max(rect.width, rect.height) * 1.15;
    const x = Number.isFinite(event?.clientX) ? event.clientX - rect.left : rect.width / 2;
    const y = Number.isFinite(event?.clientY) ? event.clientY - rect.top : rect.height / 2;

    const ripple = document.createElement('span');
    ripple.className = 'motion-ripple';
    ripple.style.width = `${size}px`;
    ripple.style.height = `${size}px`;
    ripple.style.left = `${x - size / 2}px`;
    ripple.style.top = `${y - size / 2}px`;

    el.appendChild(ripple);
    const remove = () => ripple.remove();
    ripple.addEventListener('animationend', remove, { once: true });
    window.setTimeout(remove, 900);
  }

  function press(el, event) {
    if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return;
    el.classList.add('is-pressed');
    spawnRipple(el, event);

    window.clearTimeout(pressTimers.get(el));
    pressTimers.set(
      el,
      window.setTimeout(() => {
        el.classList.remove('is-pressed');
        pressTimers.delete(el);
      }, 420)
    );
  }

  function release(el) {
    if (!el) return;
    window.clearTimeout(pressTimers.get(el));
    pressTimers.delete(el);
    el.classList.remove('is-pressed');
  }

  function bindPressFeedback() {
    document.addEventListener(
      'pointerdown',
      (event) => {
        if (event.button !== 0) return;
        const el = event.target?.closest?.(PRESSABLE);
        if (!el) return;
        press(el, event);
      },
      { passive: true }
    );

    ['pointerup', 'pointercancel', 'pointerleave'].forEach((name) => {
      document.addEventListener(
        name,
        (event) => {
          const el = event.target?.closest?.(PRESSABLE);
          if (el) release(el);
        },
        { passive: true }
      );
    });

    document.addEventListener('keydown', (event) => {
      if (event.key !== ' ' && event.key !== 'Enter') return;
      const el = event.target?.closest?.(PRESSABLE);
      if (el) press(el, null);
    });

    document.addEventListener('keyup', (event) => {
      if (event.key !== ' ' && event.key !== 'Enter') return;
      const el = event.target?.closest?.(PRESSABLE);
      if (el) release(el);
    });
  }

  function bindSpotlight() {
    document.querySelectorAll('.metric-card, .panel-card, .active-file-card').forEach((el) => {
      el.classList.add('motion-spotlight');

      el.addEventListener(
        'pointerenter',
        () => {
          if (motion.isReduced()) return;
          el.classList.add('is-pointer-active');
        },
        { passive: true }
      );

      el.addEventListener(
        'pointermove',
        (event) => {
          if (motion.isReduced()) return;
          const rect = el.getBoundingClientRect();
          if (!rect.width || !rect.height) return;
          const x = ((event.clientX - rect.left) / rect.width) * 100;
          const y = ((event.clientY - rect.top) / rect.height) * 100;
          el.style.setProperty('--spotlight-x', `${x.toFixed(2)}%`);
          el.style.setProperty('--spotlight-y', `${y.toFixed(2)}%`);
        },
        { passive: true }
      );

      el.addEventListener(
        'pointerleave',
        () => el.classList.remove('is-pointer-active'),
        { passive: true }
      );
    });
  }

  function bindTilt() {
    if (!motion.canHover()) return;

    document.querySelectorAll('.metric-card').forEach((el) => {
      el.classList.add('motion-tilt');
      let frame = 0;

      el.addEventListener(
        'pointermove',
        (event) => {
          if (motion.isReduced()) return;
          window.cancelAnimationFrame(frame);
          frame = window.requestAnimationFrame(() => {
            const rect = el.getBoundingClientRect();
            if (!rect.width || !rect.height) return;
            const px = (event.clientX - rect.left) / rect.width - 0.5;
            const py = (event.clientY - rect.top) / rect.height - 0.5;
            const max = 1.4;
            el.style.setProperty('--tilt-y', `${(px * max * 2).toFixed(2)}deg`);
            el.style.setProperty('--tilt-x', `${(-py * max * 1.7).toFixed(2)}deg`);
          });
        },
        { passive: true }
      );

      el.addEventListener(
        'pointerleave',
        () => {
          window.cancelAnimationFrame(frame);
          el.style.setProperty('--tilt-x', '0deg');
          el.style.setProperty('--tilt-y', '0deg');
        },
        { passive: true }
      );
    });
  }

  function bindMagnetism() {
    if (!motion.canHover()) return;

    document.querySelectorAll('[data-magnetic], .btn-sync-signature').forEach((el) => {
      const max = 4;

      el.addEventListener(
        'pointermove',
        (event) => {
          if (motion.isReduced()) return;
          const rect = el.getBoundingClientRect();
          if (!rect.width || !rect.height) return;
          const x = ((event.clientX - rect.left) / rect.width - 0.5) * 2 * max;
          const y = ((event.clientY - rect.top) / rect.height - 0.5) * 2 * (max * 0.6);
          el.style.setProperty('--magnet-x', `${x.toFixed(2)}px`);
          el.style.setProperty('--magnet-y', `${y.toFixed(2)}px`);
        },
        { passive: true }
      );

      el.addEventListener(
        'pointerleave',
        () => {
          el.style.setProperty('--magnet-x', '0px');
          el.style.setProperty('--magnet-y', '0px');
        },
        { passive: true }
      );
    });
  }

  function bindSegmentedSquish() {
    document.addEventListener(
      'pointerdown',
      (event) => {
        const option = event.target?.closest?.('.segmented-pill__option');
        if (!option) return;
        const indicator = option.closest('.segmented-pill')?.querySelector('.segmented-pill__indicator');
        if (!indicator) return;
        indicator.classList.add('is-squishing');
        window.setTimeout(() => indicator.classList.remove('is-squishing'), 220);
      },
      { passive: true }
    );
  }

  function bindGroupKeyboard() {
    document.addEventListener('keydown', (event) => {
      if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key)) return;
      const group = event.target?.closest?.('[role="radiogroup"], [role="tablist"]');
      if (!group) return;

      const options = Array.from(
        group.querySelectorAll('[role="radio"], [role="tab"]')
      ).filter((el) => !el.disabled && el.offsetParent !== null);

      if (options.length < 2) return;
      const index = options.indexOf(document.activeElement);
      if (index === -1) return;

      event.preventDefault();
      const direction = event.key === 'ArrowRight' || event.key === 'ArrowDown' ? 1 : -1;
      const next = options[(index + direction + options.length) % options.length];
      next.focus();
      next.click();
    });
  }

  motion.ready(() => {
    bindPressFeedback();
    bindSpotlight();
    bindTilt();
    bindMagnetism();
    bindSegmentedSquish();
    bindGroupKeyboard();
  });
})();
