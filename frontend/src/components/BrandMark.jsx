import React from 'react';
import { cn } from '../lib/utils';
import { HireCertMark } from './brand/HireCertLogo';

/** HireCert mark + serif wordmark, used in the sidebar, mobile header and auth pages */
const BrandMark = ({ compact = false, inverted = false, className }) => (
  <div className={cn('flex items-center gap-2', className)}>
    <HireCertMark />
    {!compact && (
      <span className={cn('font-serif text-[1.35rem] leading-none tracking-[-0.01em]', inverted ? 'text-white' : 'text-ink')}>HireCert</span>
    )}
  </div>
);

export default BrandMark;
