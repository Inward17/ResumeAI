/**
 * Settings > Observability: the operator's Grafana dashboard in an iframe.
 * Settings shows this tab only when GET /api/observability/config answers 200
 * (GRAFANA_URL set and the caller in OBSERVABILITY_ADMIN_EMAILS). Grafana itself
 * decides who may see the data inside the frame (docs/OBSERVABILITY.md).
 */
import React, { useState } from 'react';
import { ExternalLink } from 'lucide-react';
import { useTheme } from '../lib/theme';
import { cn } from '../lib/utils';
import { Card } from './common';

const RANGES = ['15m', '1h', '6h', '24h', '7d'];
const SERVICES = 'resumeai.+';

const explore = (base, range, datasource, query) => `${base}/explore?schemaVersion=1&orgId=1&panes=${encodeURIComponent(JSON.stringify({
  a: { datasource: datasource.uid, queries: [{ refId: 'A', datasource, ...query }], range: { from: `now-${range}`, to: 'now' } },
}))}`;

const isDark = (theme) => theme === 'dark' || (theme === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);

const ObservabilitySettings = ({ config }) => {
  const { theme } = useTheme();
  const [range, setRange] = useState('1h');
  const base = config.grafana_url;
  const dashboard = `${base}/d/${config.dashboard_uid}/resumeai?orgId=1&from=now-${range}&to=now&refresh=30s`;
  const embed = `${dashboard}&kiosk&theme=${isDark(theme) ? 'dark' : 'light'}`;

  const links = [
    { label: 'Open in Grafana', href: dashboard },
    { label: 'Explore logs', href: explore(base, range, { type: 'loki', uid: 'loki' }, { expr: `{service_name=~"${SERVICES}"}` }) },
    { label: 'Explore traces', href: explore(base, range, { type: 'tempo', uid: 'tempo' }, { queryType: 'traceql', query: `{resource.service.name=~"${SERVICES}"}` }) },
  ];

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="inline-flex rounded-md border border-line-strong p-0.5" role="radiogroup" aria-label="Time range">
          {RANGES.map((r) => (
            <button key={r} type="button" role="radio" aria-checked={range === r} onClick={() => setRange(r)}
              className={cn('rounded px-2.5 py-1 text-xs font-medium tabular-nums transition-colors',
                range === r ? 'bg-ink text-surface' : 'text-ink-3 hover:text-ink')}>
              Last {r}
            </button>
          ))}
        </div>
        <div className="flex flex-wrap gap-x-4 gap-y-1">
          {links.map(({ label, href }) => (
            <a key={label} href={href} target="_blank" rel="noopener noreferrer"
              className="inline-flex items-center gap-1.5 text-sm font-medium text-ink-2 hover:text-ink">
              {label} <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
            </a>
          ))}
        </div>
      </div>
      <Card className="overflow-hidden">
        <iframe key={embed} src={embed} title="ResumeAI service dashboard (Grafana)"
          className="block h-[calc(100vh-15rem)] min-h-[36rem] w-full bg-surface" />
      </Card>
      <p className="text-xs text-ink-3">
        Data from every workspace, refreshed every 30 seconds. Shown only to the people who run this service.
        If the frame asks you to sign in, use your Grafana login.
      </p>
    </div>
  );
};

export default ObservabilitySettings;
