import React, { useCallback, useEffect, useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { cn } from '../../lib/utils';
import { getAiUsage } from '../../services/orgService';
import { Card, CardHeader, Button, Skeleton, Segmented } from '../common';
import { SkeletonRegion, PanelSkeleton } from '../ui/skeleton';
import { ErrorCard, SOURCE_TEXT, MetricRow, StatusLine, ProviderDetails } from './shared';

const FEATURES = [
  { id: 'interviewQuestions', label: 'Interview questions' },
  { id: 'factChecker', label: 'Fact checker' },
  { id: 'coverLetters', label: 'Cover letters', hint: 'attach and re-analyse' },
  { id: 'projectReviews', label: 'Project reviews', hint: 'one call per project' },
  { id: 'jdGeneration', label: 'Job descriptions', hint: 'written with AI' },
  { id: 'scorecards', label: 'Scorecards', hint: 'suggested template and evidence brief' },
  { id: 'resumeParsing', label: 'Resume parsing', hint: 'counted as resume uploads' },
];

const SERIES = [
  { id: 'aiCalls', label: 'AI calls', summary: 'AI calls' },
  { id: 'uploads', label: 'Resume uploads', summary: 'resume uploads' },
];

const dayLabel = (iso, opts = { month: 'short', day: 'numeric' }) => new Date(`${iso}T00:00:00`).toLocaleDateString([], opts);

const HistoryChart = ({ history }) => {
  const [series, setSeries] = useState('aiCalls');
  const { summary } = SERIES.find((s) => s.id === series);
  const max = Math.max(1, ...history.map((d) => d[series]));
  const total = history.reduce((n, d) => n + d[series], 0);
  const activeDays = history.filter((d) => d.aiCalls || d.uploads).length;
  return (
    <Card className="overflow-hidden">
      <CardHeader className="flex-wrap" title="Last 30 days" subtitle={`${total.toLocaleString()} ${summary} in total`}
        action={<Segmented items={SERIES} value={series} onChange={setSeries} label="Chart series" />} />
      <div className="p-5">
        <div className="flex h-32 items-end gap-[2px] sm:gap-1" aria-hidden="true">
          {history.map((d) => (
            <div key={d.date} title={`${dayLabel(d.date)}: ${d[series]}`} className="flex h-full flex-1 items-end">
              <div className={cn('w-full rounded-t-sm', d[series] ? 'bg-primary' : 'bg-line')}
                style={{ height: d[series] ? `${Math.max(4, (d[series] / max) * 100)}%` : '2px' }} />
            </div>
          ))}
        </div>
        <div className="mt-2 flex justify-between text-xs text-ink-3" aria-hidden="true">
          <span>{dayLabel(history[0].date)}</span><span>Today</span>
        </div>
        {activeDays < 3 && (
          <p className="mt-3 text-xs text-ink-3">Daily history started recording when this page was added, so earlier days show no usage yet.</p>
        )}
        <details className="mt-3 text-sm">
          <summary className="cursor-pointer text-ink-3 hover:text-ink">Show as table</summary>
          <div className="mt-2 max-h-64 overflow-y-auto" role="region" aria-label="Daily usage" tabIndex={0}>
            <table className="w-full text-left text-sm">
              <caption className="sr-only">AI calls and resume uploads per day, last 30 days</caption>
              <thead className="text-xs text-ink-3">
                <tr><th scope="col" className="py-1 font-medium">Date</th><th scope="col" className="py-1 text-right font-medium">AI calls</th><th scope="col" className="py-1 text-right font-medium">Uploads</th></tr>
              </thead>
              <tbody className="divide-y divide-line tabular-nums">
                {[...history].reverse().map((d) => (
                  <tr key={d.date}>
                    <th scope="row" className="py-1 font-normal text-ink-2">{dayLabel(d.date, { weekday: 'short', month: 'short', day: 'numeric' })}</th>
                    <td className="py-1 text-right text-ink">{d.aiCalls}</td>
                    <td className="py-1 text-right text-ink">{d.uploads}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      </div>
    </Card>
  );
};

export const AiSettings = () => {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [refreshing, setRefreshing] = useState(false);

  const load = useCallback(async (refresh = false) => {
    setError(null);
    setRefreshing(true);
    try {
      setData(await getAiUsage(refresh));
    } catch (err) {
      setError(err.message);
    } finally {
      setRefreshing(false);
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  if (error) return <ErrorCard error={error} onRetry={() => load(true)} />;
  if (!data) {
    return (
      <SkeletonRegion label="Loading AI usage" className="space-y-6">
        <div className="rounded-lg border border-line bg-surface" aria-hidden="true">
          <div className="border-b border-line px-5 py-4"><Skeleton className="h-4 w-32" /></div>
          <div className="grid grid-cols-1 gap-5 p-5 sm:grid-cols-2">
            {[1, 2].map((i) => <div key={i} className="space-y-2"><Skeleton className="h-3.5 w-28" /><Skeleton className="h-2 rounded-full" /></div>)}
          </div>
        </div>
        <PanelSkeleton rows={4} />
      </SkeletonRegion>
    );
  }

  const resets = new Date(data.resetsAt);
  const featureMax = Math.max(1, ...FEATURES.map((f) => data.features[f.id] || 0));
  return (
    <div className="space-y-6">
      <Card>
        <CardHeader title="Today's usage" subtitle={`Daily limits for this workspace. They reset at 00:00 UTC (${resets.toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' })} your time).`} />
        <div className="grid grid-cols-1 gap-5 p-5 sm:grid-cols-2">
          {['aiCall', 'resumeUpload', 'verification'].filter((kind) => data.today[kind]).map((kind) => {
            const q = data.today[kind];
            return <MetricRow key={kind} m={{ label: q.label[0].toUpperCase() + q.label.slice(1), used: q.used, limit: q.limit, unit: 'today' }} />;
          })}
        </div>
        <p className="border-t border-line px-5 py-3 text-xs text-ink-3">The limits apply even when this workspace uses its own provider keys.</p>
      </Card>

      <Card>
        <CardHeader title="By feature" subtitle="AI calls today, per feature." />
        <ul className="divide-y divide-line">
          {FEATURES.map((f) => {
            const n = data.features[f.id] || 0;
            return (
              <li key={f.id} className="px-5 py-3">
                <div className="flex items-baseline justify-between gap-3 text-sm">
                  <span className="text-ink-2">{f.label}{f.hint && <span className="text-xs text-ink-3"> · {f.hint}</span>}</span>
                  <span className="tabular-nums text-ink">{n.toLocaleString()}</span>
                </div>
                <div className="mt-1.5 h-1 overflow-hidden rounded-full bg-line" aria-hidden="true">
                  <div className="h-full rounded-full bg-primary" style={{ width: `${(n / featureMax) * 100}%` }} />
                </div>
              </li>
            );
          })}
        </ul>
      </Card>

      <Card className="overflow-hidden">
        <CardHeader title="AI providers" subtitle="Key and model checks. Change keys on the Integrations tab."
          action={<Button size="sm" variant="secondary" onClick={() => load(true)} disabled={refreshing}>
            <RefreshCw className={cn(refreshing && 'animate-spin')} aria-hidden="true" /> Refresh
          </Button>} />
        <ul className="divide-y divide-line">
          {data.providers.map((p) => (
            <li key={p.id} className="grid grid-cols-1 gap-3 px-5 py-4 md:grid-cols-[14rem_minmax(0,1fr)]">
              <div className="space-y-1">
                <p className="text-sm font-medium text-ink">{p.name}</p>
                <p className="text-xs text-ink-3">{p.purpose}</p>
                <p className="text-xs text-ink-3">{SOURCE_TEXT[p.source]}</p>
                <StatusLine p={p} />
              </div>
              <ProviderDetails p={p} />
            </li>
          ))}
        </ul>
      </Card>

      <HistoryChart history={data.history} />
    </div>
  );
};

/* ── Integrations ──────────────────────────────────────────────────── */
