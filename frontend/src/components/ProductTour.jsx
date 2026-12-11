import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Sparkles, X } from 'lucide-react';
import { useAuth } from '../hooks/useAuth';
import { Button } from './common';
import { cn } from '../lib/utils';

const AUTH_BYPASS = import.meta.env.DEV && import.meta.env.VITE_AUTH_DISABLED === 'true';
const storageKey = (uid) => `resumeai.tour_done:${uid}`;

const STEPS = [
  {
    id: 'overview',
    title: 'Overview',
    body: 'Your workspace snapshot and quick-start checklist. Try a sample pipeline anytime without spending AI credits.',
  },
  {
    id: 'jobs',
    title: 'Jobs',
    body: 'Create roles, upload resumes in batches, and review skill-by-skill matches plus GitHub and LinkedIn verification.',
  },
  {
    id: 'interviews',
    title: 'Interviews',
    body: 'Schedule slots with Google or Microsoft Calendar, use AI interview kits, and submit blind scorecards.',
  },
  {
    id: 'reports',
    title: 'Reports',
    body: 'Track hiring funnel conversion, spot stuck candidates, and export CSV reports.',
  },
  {
    id: 'settings',
    title: 'Settings',
    body: 'Manage team roles, workspace API keys, verification mode, blind screening, and data retention.',
  },
];

const findVisibleTarget = (id) => {
  const nodes = document.querySelectorAll(`[data-tour="${id}"]`);
  for (const el of nodes) {
    const rect = el.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) return rect;
  }
  return null;
};

const ProductTour = () => {
  const { user, loading } = useAuth();
  const [open, setOpen] = useState(false);
  const [step, setStep] = useState(0);
  const [rect, setRect] = useState(null);
  const cardRef = useRef(null);
  const previousFocusRef = useRef(null);

  const markDone = useCallback(() => {
    if (!user?.uid) return;
    try {
      localStorage.setItem(storageKey(user.uid), '1');
    } catch {
      /* blocked storage: still closes for this session */
    }
  }, [user?.uid]);

  const openTour = useCallback(() => {
    previousFocusRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setStep(0);
    setOpen(true);
  }, []);

  const finish = useCallback(() => {
    markDone();
    setOpen(false);
    const target = previousFocusRef.current;
    previousFocusRef.current = null;
    if (target && target.isConnected) {
      requestAnimationFrame(() => target.focus());
    }
  }, [markDone]);

  // Open automatically once per signed-in user (never in dev AUTH_BYPASS / Playwright)
  useEffect(() => {
    if (loading || !user?.uid || AUTH_BYPASS) return;
    try {
      if (!localStorage.getItem(storageKey(user.uid))) {
        openTour();
      }
    } catch {
      /* private mode: skip auto-launch so it doesn't repeat every refresh */
    }
  }, [loading, user?.uid, openTour]);

  // Allow replaying the tour from anywhere via custom event
  useEffect(() => {
    window.addEventListener('resumeai:tour', openTour);
    return () => window.removeEventListener('resumeai:tour', openTour);
  }, [openTour]);

  // Track highlighted nav element rect on step change / resize
  useEffect(() => {
    if (!open) return undefined;
    const update = () => setRect(findVisibleTarget(STEPS[step].id));
    update();
    window.addEventListener('resize', update);
    return () => window.removeEventListener('resize', update);
  }, [open, step]);

  // Trap Tab inside the modal card and close on Escape
  useEffect(() => {
    if (!open) return undefined;
    const onKeyDown = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        finish();
        return;
      }
      if (e.key !== 'Tab' || !cardRef.current) return;
      const focusables = Array.from(
        cardRef.current.querySelectorAll(
          'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ),
      );
      if (focusables.length === 0) {
        e.preventDefault();
        cardRef.current.focus();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      if (e.shiftKey) {
        if (!cardRef.current.contains(active) || active === first || active === cardRef.current) {
          e.preventDefault();
          last.focus();
        }
      } else if (!cardRef.current.contains(active) || active === last) {
        e.preventDefault();
        first.focus();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, finish]);

  useEffect(() => {
    if (open) cardRef.current?.focus();
  }, [open]);

  useEffect(() => {
    if (open && cardRef.current && !cardRef.current.contains(document.activeElement)) {
      cardRef.current.focus();
    }
  }, [open, step]);

  if (!open) return null;

  const current = STEPS[step];
  const isLast = step === STEPS.length - 1;
  const isDesktop = typeof window !== 'undefined' && window.innerWidth >= 768;

  const cardStyle = isDesktop && rect
    ? {
        left: `${Math.min(rect.right + 14, window.innerWidth - 336)}px`,
        top: `${Math.min(Math.max(16, rect.top - 12), window.innerHeight - 236)}px`,
      }
    : undefined;

  return (
    <div className="pointer-events-none fixed inset-0 z-50" aria-live="polite">
      {/* Soft blurred scrim over main content only, keeping sidebar/bottom nav crisp and readable */}
      <div
        className="pointer-events-auto fixed inset-x-0 bottom-14 top-0 bg-canvas/45 backdrop-blur-[2px] transition-opacity duration-200 motion-reduce:transition-none md:bottom-0 md:left-60"
        onClick={finish}
        aria-hidden="true"
      />

      {/* Spotlight ring around the active navigation item */}
      {rect && (
        <div
          aria-hidden="true"
          className="pointer-events-none fixed z-10 rounded-lg border-2 border-primary bg-primary/5 shadow-[0_0_0_4px_rgb(var(--primary)/0.18)] transition-all duration-200 motion-reduce:transition-none"
          style={{
            left: `${rect.left - 3}px`,
            top: `${rect.top - 3}px`,
            width: `${rect.width + 6}px`,
            height: `${rect.height + 6}px`,
          }}
        />
      )}

      {/* Glassmorphic tour card */}
      <div
        ref={cardRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="tour-title"
        tabIndex={-1}
        style={cardStyle}
        className={cn(
          'pointer-events-auto fixed z-20 w-[min(20rem,calc(100vw-2rem))] rounded-xl border border-line-strong/80 bg-surface/85 p-4 text-ink shadow-pop backdrop-blur-md outline-none transition-all duration-200 motion-reduce:transition-none',
          !(isDesktop && rect) && 'bottom-20 left-1/2 -translate-x-1/2 md:bottom-auto md:top-1/2 md:-translate-y-1/2',
        )}
      >
        <div className="mb-2.5 flex items-center justify-between gap-2">
          <span className="inline-flex items-center gap-1.5 rounded-full bg-primary-soft px-2.5 py-0.5 text-[11px] font-semibold text-primary-soft-fg">
            <Sparkles className="h-3 w-3" aria-hidden="true" />
            Step {step + 1} of {STEPS.length}
          </span>
          <button
            type="button"
            onClick={finish}
            className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs font-medium text-ink-3 transition-colors hover:bg-subtle hover:text-ink"
          >
            Skip
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>

        <h3 id="tour-title" className="text-sm font-semibold text-ink">
          {current.title}
        </h3>
        <p className="mt-1 text-xs leading-relaxed text-ink-2">
          {current.body}
        </p>

        <div className="mt-4 flex items-center justify-between gap-3">
          <div className="flex items-center gap-1.5" aria-hidden="true">
            {STEPS.map((s, i) => (
              <span
                key={s.id}
                className={cn(
                  'h-1.5 rounded-full transition-all duration-200 motion-reduce:transition-none',
                  i === step ? 'w-4 bg-primary' : 'w-1.5 bg-line-strong',
                )}
              />
            ))}
          </div>
          <div className="flex items-center gap-1.5">
            {step > 0 && (
              <Button variant="ghost" size="sm" onClick={() => setStep((s) => s - 1)}>
                Back
              </Button>
            )}
            <Button
              variant="primary"
              size="sm"
              onClick={() => (isLast ? finish() : setStep((s) => s + 1))}
            >
              {isLast ? 'Done' : 'Next'}
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
};

export default ProductTour;
