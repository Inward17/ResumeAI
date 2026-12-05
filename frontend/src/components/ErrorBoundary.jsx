import React from 'react';
import { AlertTriangle } from 'lucide-react';
import BrandMark from './BrandMark';
import { Button } from './common';
import { reportError } from '../lib/errorReporting';

/** Catches render errors anywhere in the app: reports them and shows a way out instead of a blank page */
export default class ErrorBoundary extends React.Component {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidCatch(error, info) {
    reportError('react', error, info?.componentStack);
  }

  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <div className="flex min-h-screen items-center justify-center bg-canvas p-4">
        <div className="w-full max-w-md rounded-lg border border-line bg-surface p-8" role="alert">
          <BrandMark />
          <div className="mt-6 flex items-start gap-3">
            <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-warning" aria-hidden="true" />
            <div>
              <h1 className="text-lg font-semibold text-ink">Something went wrong</h1>
              <p className="mt-1 text-sm text-ink-3">
                This page hit an error and has been reported. Reload to try again; your saved work is not affected.
              </p>
              <Button className="mt-4" onClick={() => window.location.reload()}>Reload page</Button>
            </div>
          </div>
        </div>
      </div>
    );
  }
}
