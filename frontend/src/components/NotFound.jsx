import React from 'react';
import { Link } from 'react-router-dom';
import HireCertLogo from './brand/HireCertLogo';
import { buttonClass } from './common';

/** Unknown address. App.jsx marks every non-public route noindex, this one included. */
const NotFound = () => (
  <div className="flex min-h-[100dvh] items-center justify-center bg-canvas p-4">
    <main className="w-full max-w-md text-center">
      <Link to="/" aria-label="Home" className="inline-block"><HireCertLogo /></Link>
      <h1 className="mt-8 font-serif text-4xl leading-tight text-ink">Page not found</h1>
      <p className="mt-3 text-sm text-ink-3">This address doesn&apos;t match any page. It may have moved, or the link may be wrong.</p>
      <div className="mt-6 flex justify-center gap-3">
        <Link to="/" className={buttonClass('secondary')}>Back to home</Link>
        <Link to="/dashboard" className={buttonClass('primary')}>Go to dashboard</Link>
      </div>
    </main>
  </div>
);

export default NotFound;
