import React, { useCallback, useEffect, useState } from 'react';
import { ExternalLink } from 'lucide-react';
import { getUsage } from '../../services/orgService';
import { Skeleton, StatStrip } from '../common';
import { SkeletonRegion } from '../ui/skeleton';
import { ErrorCard } from './shared';

export const UsageSettings = () => {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      setData(await getUsage());
    } catch (err) {
      setError(err.message);
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  if (error) return <ErrorCard error={error} onRetry={load} />;
  if (!data) {
    return (
      <SkeletonRegion label="Loading plan and usage">
        <Skeleton className="h-3 w-24" />
        <Skeleton className="mt-2 h-8 w-32" />
        <Skeleton className="mt-2 h-4 w-full max-w-lg" />
        <Skeleton className="mt-4 h-24 rounded-lg" />
      </SkeletonRegion>
    );
  }

  const w = data.workspace;
  return (
    <div className="space-y-6">
      <div>
        <div className="mb-3">
          <p className="text-xs font-medium uppercase tracking-[0.08em] text-ink-3">Current plan</p>
          <p className="font-serif text-3xl text-ink">{data.plan}</p>
          <p className="text-sm text-ink-3">No seat caps from ResumeAI. Daily AI limits are on the AI tab; provider keys and their limits on Integrations.</p>
        </div>
        <StatStrip items={[
          { label: 'Candidates this month', value: w.candidates_this_month, sub: `${w.candidates_total} in total` },
          { label: 'Jobs', value: w.jobs, sub: `${w.active_jobs} active` },
          { label: 'Members', value: w.members },
          { label: 'API keys', value: w.api_keys },
        ]} />
      </div>
      <p className="flex items-center gap-1.5 text-xs text-ink-3">
        <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" /> Billing for each service happens in that provider's own dashboard.
      </p>
    </div>
  );
};

/* ── Data retention ────────────────────────────────────────────────── */
