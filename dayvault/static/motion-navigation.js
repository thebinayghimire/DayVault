/**
 * DAYVAULT MOTION NAVIGATION
 * Native overlay choreography, focus containment, scroll locking and pane transitions.
 */

(() => {
  'use strict';

  const motion = window.DayVaultMotion;
  if (!motion) return;

  const root = document.documentElement;
  const openOverlays = new Set();
  const handles = new WeakMap();
  const backgroundTargets = ['appHeader', 'mainContent', 'galleryView', 'systemBannerSlot', 'skipContentLink']
    .map((id) => document.getElementById(id))
    .filter(Boolean);

  function syncScrollLock() {
    const locked = openOverlays.size > 0;
    if (locked) {
      const scrollbar = Math.max(0, window.innerWidth - root.clientWidth);
      root.style.setProperty('--motion-scrollbar-comp', `${scrollbar}px`);
    }
    root.classList.toggle('motion-scroll-locked', locked);
    backgroundTargets.forEach((el) => {
      try {
        el.inert = locked;
      } catch {
        /* inert is progressive enhancement */
      }
    });
  }

  function collectFocusable(overlay) {
    return Array.from(
      overlay.querySelectorAll(
        'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
      )
    ).filter((el) => !el.hidden && el.offsetParent !== null);
  }

  function trapFocus(overlay) {
    const onKeyDown = (event) => {
      if (event.key !== 'Tab') return;
      const focusable = collectFocusable(overlay);
      if (!focusable.length) return;

      const first = focusable[0];
      const last = focusable[focusable.length - 1];

      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };

    overlay.addEventListener('keydown', onKeyDown);
    return () => overlay.removeEventListener('keydown', onKeyDown);
  }

  function focusElement(el) {
    if (!el || typeof el.focus !== 'function') return;
    try {
      el.focus({ preventScroll: true });
    } catch {
      el.focus();
    }
  }

  function openOverlay(overlay, options = {}) {
    if (!overlay) return;

    const previous = handles.get(overlay);
    if (previous) {
      if (previous.timer) window.clearTimeout(previous.timer);
      if (previous.closing) previous.closing = false;
      overlay.classList.remove('is-closing');
    }

    const handle = {
      closing: false,
      backdrop: options.backdrop || null,
      returnFocus: options.returnFocus || document.activeElement,
      trap: previous?.trap || null,
      timer: null,
    };
    handles.set(overlay, handle);
    openOverlays.add(overlay);

    overlay.hidden = false;
    if (handle.backdrop) handle.backdrop.hidden = false;
    overlay.dataset.motionState = 'opening';

    window.requestAnimationFrame(() => {
      if (!handle.closing) overlay.dataset.motionState = 'open';
    });

    if (!handle.trap) handle.trap = trapFocus(overlay);
    syncScrollLock();

    const target =
      options.focus ||
      overlay.querySelector(
        '[autofocus], .icon-btn, button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])'
      );

    if (motion.isReduced()) {
      focusElement(target);
    } else {
      window.setTimeout(() => {
        if (!handle.closing) focusElement(target);
      }, 70);
    }

    motion.emit('overlay-open', { overlay });
  }

  function closeOverlay(overlay, options = {}) {
    if (!overlay) return;
    const handle = handles.get(overlay);
    if (overlay.hidden || !handle || handle.closing) return;

    handle.closing = true;
    overlay.dataset.motionState = 'closing';
    if (handle.backdrop) handle.backdrop.dataset.motionState = 'closing';

    const animated = overlay.querySelector('.settings-modal__window') || overlay;
    let finished = false;

    const finish = () => {
      if (finished) return;
      finished = true;

      if (handle.timer) window.clearTimeout(handle.timer);
      overlay.hidden = true;
      if (handle.backdrop) handle.backdrop.hidden = true;
      delete overlay.dataset.motionState;
      if (handle.backdrop) delete handle.backdrop.dataset.motionState;

      handle.trap?.();
      openOverlays.delete(overlay);
      handles.delete(overlay);
      syncScrollLock();

      const returnFocus = options.returnFocus || handle.returnFocus;
      focusElement(returnFocus);
      motion.emit('overlay-close', { overlay });
    };

    animated.addEventListener('animationend', finish, { once: true });
    const wait = motion.isReduced() ? 60 : Math.max(120, motion.duration('exit') + 70);
    handle.timer = window.setTimeout(finish, wait);
  }

  function revealPane(pane, direction = 1) {
    if (!pane || pane.hidden) return;

    const title = document.getElementById('settingsActiveTabTitle');
    if (title) {
      title.classList.remove('is-swapping');
      void title.offsetWidth;
      title.classList.add('is-swapping');
      window.setTimeout(() => title.classList.remove('is-swapping'), 420);
    }

    if (motion.isOff()) return;

    pane.classList.remove('is-pane-forward', 'is-pane-backward');
    void pane.offsetWidth;
    pane.classList.add(direction >= 0 ? 'is-pane-forward' : 'is-pane-backward');

    const clear = () => pane.classList.remove('is-pane-forward', 'is-pane-backward');
    pane.addEventListener('animationend', clear, { once: true });
    window.setTimeout(clear, 520);
  }

  motion.navigation = {
    open: openOverlay,
    close: closeOverlay,
    revealPane,
    isOpen(overlay) {
      return openOverlays.has(overlay);
    },
  };
})();
