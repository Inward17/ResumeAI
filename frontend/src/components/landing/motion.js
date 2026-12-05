import { useEffect, useLayoutEffect, useRef, useState } from 'react';

/*
 * Small motion helpers for the HireCert landing page. All of them do nothing with
 * prefers-reduced-motion (or without IntersectionObserver), so the page then renders
 * its final, static state. They only write CSS variables, transforms or text.
 */

export const reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;
const canObserve = () => 'IntersectionObserver' in window && !reducedMotion();

// Runs fn now and at most once per frame on scroll/resize
const onScrollFrame = (fn) => {
  let frame = 0;
  const run = () => { frame = 0; fn(); };
  const schedule = () => { if (!frame) frame = requestAnimationFrame(run); };
  fn();
  window.addEventListener('scroll', schedule, { passive: true });
  window.addEventListener('resize', schedule);
  return () => {
    cancelAnimationFrame(frame);
    window.removeEventListener('scroll', schedule);
    window.removeEventListener('resize', schedule);
  };
};

// Sets --p from 0 to 1 as the element scrolls through the viewport. Unset (reduced motion) reads as 1.
export const useScrollProgress = (start = 0.85, span = 0.35) => {
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    if (!el || reducedMotion()) return undefined;
    return onScrollFrame(() => {
      const { top, height } = el.getBoundingClientRect();
      const vh = window.innerHeight;
      const p = (vh * start - top) / (height + vh * span);
      el.style.setProperty('--p', Math.min(1, Math.max(0, p)).toFixed(3));
    });
  }, [start, span]);
  return ref;
};

// Thin bar in the header showing how far down the page the reader is
export const usePageProgress = () => {
  const ref = useRef(null);
  useEffect(() => onScrollFrame(() => {
    const max = document.documentElement.scrollHeight - window.innerHeight;
    if (ref.current) ref.current.style.transform = `scaleX(${max > 0 ? Math.min(1, window.scrollY / max) : 0})`;
  }), []);
  return ref;
};

// Which of the given section ids is under the middle of the viewport (null in the hero)
export const useActiveSection = (ids) => {
  const [active, setActive] = useState(null);
  useEffect(() => {
    if (!('IntersectionObserver' in window)) return undefined;
    const inView = new Set();
    const io = new IntersectionObserver((entries) => {
      entries.forEach((e) => (e.isIntersecting ? inView.add(e.target.id) : inView.delete(e.target.id)));
      setActive(ids.find((id) => inView.has(id)) ?? null);
    }, { rootMargin: '-45% 0px -50% 0px' });
    ids.forEach((id) => { const el = document.getElementById(id); if (el) io.observe(el); });
    return () => io.disconnect();
  }, [ids]);
  return active;
};

// Index of the child (data-step) of ref that crosses the middle of the viewport
export const useActiveStep = () => {
  const ref = useRef(null);
  const [active, setActive] = useState(0);
  useEffect(() => {
    const el = ref.current;
    if (!el || !('IntersectionObserver' in window)) return undefined;
    const io = new IntersectionObserver((entries) => {
      entries.forEach((e) => { if (e.isIntersecting) setActive(Number(e.target.dataset.step)); });
    }, { rootMargin: '-50% 0px -50% 0px' });
    [...el.children].forEach((child) => io.observe(child));
    return () => io.disconnect();
  }, []);
  return [ref, active];
};

/*
 * Counts every [data-count] inside ref up from 0 when it enters the view.
 * The markup holds the final number, so without JS or with reduced motion it is
 * simply shown. data-count-delay (ms) holds the start, e.g. for the hero chip.
 */
export const useCountUp = () => {
  const ref = useRef(null);
  useLayoutEffect(() => {
    const root = ref.current;
    if (!root || !canObserve()) return undefined;
    const els = [...root.querySelectorAll('[data-count]')];
    const frames = new Set();
    const timers = new Set();
    const run = (el) => {
      const target = Number(el.dataset.count);
      const t0 = performance.now();
      const tick = (now) => {
        const t = Math.min(1, (now - t0) / 1100);
        el.textContent = String(Math.round(target * (1 - (1 - t) ** 3)));
        if (t < 1) frames.add(requestAnimationFrame(tick));
      };
      frames.add(requestAnimationFrame(tick));
    };
    const io = new IntersectionObserver((entries) => {
      entries.forEach(({ isIntersecting, target: el }) => {
        if (!isIntersecting) return;
        io.unobserve(el);
        timers.add(setTimeout(() => run(el), Number(el.dataset.countDelay || 0)));
      });
    }, { threshold: 0.5 });
    els.forEach((el) => { el.textContent = '0'; io.observe(el); });
    return () => {
      io.disconnect();
      frames.forEach(cancelAnimationFrame);
      timers.forEach(clearTimeout);
      els.forEach((el) => { el.textContent = el.dataset.count; });
    };
  }, []);
  return ref;
};

// Hero depth: --mx/--my (-1..1) follow a fine pointer, --sy is the scroll offset in px
export const useParallax = () => {
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    if (!el || reducedMotion()) return undefined;
    let mx = 0;
    let my = 0;
    let frame = 0;
    const apply = () => {
      frame = 0;
      el.style.setProperty('--mx', mx.toFixed(3));
      el.style.setProperty('--my', my.toFixed(3));
    };
    const onMove = (e) => {
      mx = (e.clientX / window.innerWidth) * 2 - 1;
      my = (e.clientY / window.innerHeight) * 2 - 1;
      if (!frame) frame = requestAnimationFrame(apply);
    };
    const fine = window.matchMedia('(pointer: fine)').matches;
    if (fine) window.addEventListener('pointermove', onMove, { passive: true });
    const stop = onScrollFrame(() => el.style.setProperty('--sy', Math.min(window.scrollY, 1200).toFixed(0)));
    return () => {
      stop();
      cancelAnimationFrame(frame);
      if (fine) window.removeEventListener('pointermove', onMove);
    };
  }, []);
  return ref;
};

// Cursor-following light on [data-spot] cards inside ref (sets --x/--y in px)
export const useSpotlight = () => {
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    if (!el || reducedMotion() || !window.matchMedia('(pointer: fine)').matches) return undefined;
    const onMove = (e) => {
      const card = e.target.closest?.('[data-spot]');
      if (!card) return;
      const r = card.getBoundingClientRect();
      card.style.setProperty('--x', `${Math.round(e.clientX - r.left)}px`);
      card.style.setProperty('--y', `${Math.round(e.clientY - r.top)}px`);
    };
    el.addEventListener('pointermove', onMove, { passive: true });
    return () => el.removeEventListener('pointermove', onMove);
  }, []);
  return ref;
};
