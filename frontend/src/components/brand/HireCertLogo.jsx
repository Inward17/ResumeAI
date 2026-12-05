import React, { useId } from 'react';
import { cn } from '../../lib/utils';

// Shield cut from a page: the top-right corner is folded over, and a check is cut through.
const BODY = 'M6 4h14l6 6v6.5c0 6.2-4.2 10.6-10 12.5C10.2 27.1 6 22.7 6 16.5V4z';
const FLAP = 'M20 4l6 6h-6z';
const CHECK = 'M11 16.6l3.6 3.6 7-7.2';

/**
 * HireCert mark (and optional wordmark). `variant="color"` uses trust green;
 * `variant="mono"` uses currentColor. The check and fold are cut out, so the mark
 * works on any background. Decorative by default; pass `title` when it stands alone.
 */
export const HireCertMark = ({ variant = 'color', title, className }) => {
  const mask = `hc-m${useId().replace(/[^a-zA-Z0-9]/g, '')}`;
  const mono = variant === 'mono';
  return (
    <svg viewBox="0 0 32 32" className={cn('h-6 w-6 shrink-0', className)}
      role={title ? 'img' : undefined} aria-label={title} aria-hidden={title ? undefined : true}>
      <mask id={mask}>
        <rect width="32" height="32" fill="#fff" />
        <path d={FLAP} fill="#000" stroke="#000" strokeWidth="2.4" strokeLinejoin="round" />
        <path d={CHECK} fill="none" stroke="#000" strokeWidth="2.8" strokeLinecap="round" strokeLinejoin="round" />
      </mask>
      <path d={BODY} mask={`url(#${mask})`} fill={mono ? 'currentColor' : '#16A34A'} />
      <path d={FLAP} fill={mono ? 'currentColor' : '#4ADE80'} opacity={mono ? 0.55 : 1} />
    </svg>
  );
};

/** Mark + "HireCert" set in the landing page's display serif */
const HireCertLogo = ({ variant = 'color', className, markClassName }) => (
  <span className={cn('inline-flex items-center gap-2', className)}>
    <HireCertMark variant={variant} className={markClassName} />
    <span className="font-display text-[1.35rem] font-medium leading-none tracking-[-0.01em]">HireCert</span>
  </span>
);

export default HireCertLogo;
