import React from 'react';
import { AlertTriangle } from 'lucide-react';
import BrandMark from './BrandMark';
import { Button } from './common';
import { reportError } from '../lib/errorReporting';
import { cn } from '../lib/utils';

// How Chrome, Firefox and Safari word a page file that didn't load
const FILE_MISSING = /dynamically imported module|importing a module script failed|unable to preload css/i;

/**
 * Catches render errors: reports them and shows a way out instead of a blank page.
 * `inPage`: only the page area is replaced, so the menu around it keeps working.
 */
export default class ErrorBoundary extends React.Component {
  state = { failed: false };

  static getDerivedStateFromError(error) {
    return { failed: true, fileMissing: FILE_MISSING.test(error?.message) };
  }

  componentDidCatch(error, info) {
    reportError('react', error, info?.componentStack);
  }

  render() {
    if (!this.state.failed) return this.props.children;
    const { inPage } = this.props;
    return (
      <div className={cn('flex items-center justify-center bg-canvas p-4', inPage ? 'min-h-full' : 'min-h-screen')}>
        <div className="w-full max-w-md rounded-lg border border-line bg-surface p-8" role="alert">
          {!inPage && <BrandMark className="mb-6" />}
          <div className="flex items-start gap-3">
            <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-warning" aria-hidden="true" />
            <div>
              <h1 className="text-lg font-semibold text-ink">{this.state.fileMissing ? "This page couldn't load" : 'Something went wrong'}</h1>
              <p className="mt-1 text-sm text-ink-3">
                {this.state.fileMissing
                  ? 'You may be offline, or HireCert was updated while this tab was open. Reload to try again; your saved work is not affected.'
                  : 'This page hit an error and has been reported. Reload to try again; your saved work is not affected.'}
              </p>
              <Button className="mt-4" onClick={() => window.location.reload()}>Reload page</Button>
            </div>
          </div>
        </div>
      </div>
    );
  }
}
