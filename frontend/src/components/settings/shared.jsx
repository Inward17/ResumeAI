/** Pieces shared by the settings tabs: copy-to-clipboard, error card, provider status and metrics. */
import React, { useState } from 'react';
import { AlertTriangle } from 'lucide-react';
import { useToast } from '../../hooks/use-toast';
import { cn } from '../../lib/utils';
import { Card, Button, Select, EmptyState } from '../common';

export const useCopy = () => {
  const { toast } = useToast();
  const [copied, setCopied] = useState(null);
  const copy = async (text, id = text) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(id);
      setTimeout(() => setCopied((c) => (c === id ? null : c)), 1500);
    } catch {
      toast({ title: 'Could not copy', description: 'Select the text and copy it manually.', variant: 'destructive' });
    }
  };
  return { copy, copied };
};

export const ErrorCard = ({ error, onRetry }) => (
  <Card>
    <EmptyState icon={AlertTriangle} title="Couldn't load this section" description={error}
      action={<Button variant="secondary" onClick={onRetry}>Try again</Button>} />
  </Card>
);

/* ── Team ──────────────────────────────────────────────────────────── */


export const STATUS = {
  ok: { dot: 'bg-success', text: 'Connected' },
  limited: { dot: 'bg-warning', text: 'No key — public limits' },
  error: { dot: 'bg-danger', text: 'Error' },
  not_configured: { dot: 'bg-ink-3', text: 'Not configured' },
};

export const SOURCE_TEXT = {
  workspace: 'Using your workspace key',
  server: 'Using server key',
  none: 'Not configured',
};

export const fmt = (n, unit) => (n == null ? '—' : unit === 'USD' ? `$${Number(n).toFixed(2)}` : Number(n).toLocaleString());

export const timeOf = (iso) => (iso ? new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '');

export const Meter = ({ pct }) => (
  <div className="mt-1.5 h-1 overflow-hidden rounded-full bg-line" aria-hidden="true">
    <div className={cn('h-full rounded-full', pct >= 90 ? 'bg-danger' : pct >= 70 ? 'bg-warning' : 'bg-success')} style={{ width: `${pct}%` }} />
  </div>
);

export const MetricRow = ({ m }) => {
  const pct = m.limit ? Math.min(100, Math.round(((m.used || 0) / m.limit) * 100)) : null;
  return (
    <div>
      <div className="flex items-baseline justify-between gap-3 text-sm">
        <span className="text-ink-2">{m.label}</span>
        <span className="tabular-nums text-ink">
          {m.used != null && m.limit != null ? <>{fmt(m.used, m.unit)} <span className="text-ink-3">of {fmt(m.limit, m.unit)}</span></>
            : m.used != null ? fmt(m.used, m.unit) : fmt(m.limit, m.unit)}
        </span>
      </div>
      {pct != null && <Meter pct={pct} />}
      <p className="mt-1 text-xs text-ink-3">
        {[m.unit !== 'USD' && m.unit, m.resetsAt && `resets ${new Date(m.resetsAt).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })}`].filter(Boolean).join(' · ')}
      </p>
    </div>
  );
};

export const StatusLine = ({ p }) => {
  const st = STATUS[p.status] || STATUS.error;
  return (
    <p className="flex items-center gap-1.5 text-xs text-ink-2">
      <span className={cn('h-2 w-2 shrink-0 rounded-full', st.dot)} aria-hidden="true" />
      {st.text}{p.checkedAt && <span className="text-ink-3">· checked {timeOf(p.checkedAt)}</span>}
    </p>
  );
};

export const ProviderDetails = ({ p }) => (
  <div className="space-y-3">
    {p.error && <p className="text-sm text-danger">{p.error}</p>}
    {p.metrics.map((m) => <MetricRow key={m.label} m={m} />)}
    {p.note && <p className="text-xs text-ink-3">{p.note}</p>}
  </div>
);

/* ── AI ────────────────────────────────────────────────────────────── */
