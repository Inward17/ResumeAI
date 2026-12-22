import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Download, Loader2, Upload } from 'lucide-react';
import { useToast } from '../../hooks/use-toast';
import { cn } from '../../lib/utils';
import { fromXml, toXml } from '../../lib/scoringXml';
import { getScoring, rescoreJob, saveScoring } from '../../services/orgService';
import { ConfirmDialog } from '../Modal';
import { Card, CardHeader, Button, Input } from '../common';
import { SkeletonRegion, PanelSkeleton } from '../ui/skeleton';
import { ErrorCard } from './shared';

const SETS = [
  {
    id: 'role_match', title: 'Role match', subtitle: 'Where a job’s skills show up. The more a place counts, the more a skill found there adds.',
    note: 'A skill found only in the skills list never scores above 60%, whatever its weight.',
    rows: [
      ['experience', 'Work experience', 'Used in a job they held'],
      ['projects', 'Projects', 'Used in a project on the resume'],
      ['github', 'GitHub code', 'Shown in their public repositories'],
      ['skills', 'Skills list', 'Only listed by the candidate'],
    ],
  },
  {
    id: 'credibility', title: 'Credibility', subtitle: 'How much each outside check counts.',
    note: 'A check that couldn’t run is left out and the others share its part, so nobody loses points for it.',
    rows: [
      ['github', 'GitHub', 'The work looks like their own'],
      ['linkedin', 'LinkedIn', 'The profile agrees with the resume'],
      ['web', 'Web check', 'Employers and schools exist. This check alone reaches 50% at most'],
    ],
  },
];

const total = (set) => Object.values(set).reduce((sum, v) => sum + (Number(v) || 0), 0);
const same = (a, b) => SETS.every(({ id, rows }) => rows.every(([key]) => Number(a[id][key]) === Number(b[id][key])));
const people = (n) => `${n} candidate${n === 1 ? '' : 's'}`;

const WeightSet = ({ set, values, disabled, onChange }) => {
  const sum = total(values);
  return (
    <Card>
      <CardHeader title={set.title} subtitle={set.subtitle} />
      <div className="divide-y divide-line px-5" role="group" aria-label={set.title}>
        {set.rows.map(([key, label, hint]) => {
          const id = `weight-${set.id}-${key}`;
          return (
            <div key={key} className="flex items-center justify-between gap-4 py-3">
              <div className="min-w-0">
                <label htmlFor={id} className="text-sm font-medium text-ink">{label}</label>
                <p id={`${id}-hint`} className="text-xs text-ink-3">{hint}</p>
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                <Input id={id} type="number" inputMode="numeric" min={0} max={100} step={1} value={values[key]} disabled={disabled}
                  aria-describedby={`${id}-hint`} className="w-20 text-right tabular-nums"
                  onChange={(e) => onChange(key, e.target.value === '' ? '' : Math.max(0, Math.min(100, Math.trunc(Number(e.target.value)) || 0)))} />
                <span className="text-sm text-ink-3" aria-hidden="true">%</span>
              </div>
            </div>
          );
        })}
      </div>
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 border-t border-line px-5 py-3">
        <p className="text-xs text-ink-3">{set.note}</p>
        <p role="status" className={cn('ml-auto text-sm font-medium tabular-nums', sum === 100 ? 'text-ink' : 'text-danger')}>
          Total {sum}%{sum !== 100 && ` — ${sum < 100 ? `add ${100 - sum}` : `remove ${sum - 100}`}`}
        </p>
      </div>
    </Card>
  );
};

/** Open jobs still scored with other weights; each is re-scored only when someone asks. */
const OtherJobs = ({ jobs, blocked, onDone }) => {
  const { toast } = useToast();
  const [asking, setAsking] = useState(null);
  const [running, setRunning] = useState(null); // { id, done }

  // Leaving the page stops it part-way: warn, and it can be continued from here
  useEffect(() => {
    if (!running) return undefined;
    const warn = (e) => e.preventDefault();
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [running]);

  const run = async (job) => {
    setRunning({ id: job.id, done: 0 });
    try {
      const { rescored, failed } = await rescoreJob(job.id, (done) => setRunning({ id: job.id, done }));
      toast(failed
        ? { title: `${people(failed)} could not be re-scored`, description: 'Re-score the job again to retry them.', variant: 'destructive' }
        : { title: 'Job re-scored', description: rescored ? `${people(rescored)} in ${job.title}.` : `${job.title} uses the new scoring.` });
    } catch (err) {
      toast({ title: 'Re-scoring stopped', description: err.message, variant: 'destructive' });
    } finally {
      setRunning(null);
      onDone();
    }
  };

  return (
    <Card>
      <CardHeader title="Jobs on other scoring"
        subtitle="A job keeps the scoring it started with, so its candidates are compared by the same rules. Re-score a job to move all of them together." />
      <ul className="divide-y divide-line">
        {jobs.map((job) => {
          const busy = running?.id === job.id;
          return (
            <li key={job.id} className="flex flex-wrap items-center justify-between gap-3 px-5 py-3">
              <div className="min-w-0">
                <p className="truncate text-sm font-medium text-ink">{job.title}</p>
                <p className="text-xs text-ink-3" role={busy ? 'status' : undefined}>
                  {busy ? `Re-scored ${running.done} of ${job.outdated}. Keep this page open.`
                    : job.outdated < job.candidates ? `${job.outdated} of ${people(job.candidates)} still on the old scoring` : people(job.candidates)}
                </p>
              </div>
              <Button variant="secondary" size="sm" disabled={!!running || blocked} onClick={() => setAsking(job)} aria-label={`Re-score ${job.title}`}>
                {busy && <Loader2 className="animate-spin" aria-hidden="true" />} Re-score
              </Button>
            </li>
          );
        })}
      </ul>
      {blocked && <p className="border-t border-line px-5 py-3 text-xs text-ink-3">Save or undo your changes above first.</p>}
      <ConfirmDialog open={!!asking} onOpenChange={(open) => !open && setAsking(null)}
        title={`Re-score ${asking?.title}?`}
        description={`${people(asking?.outdated ?? 0)} will get new scores, and their order may change. Stages, notes and past decisions stay as they are. No outside checks run again.`}
        confirmLabel="Re-score"
        danger={false}
        onConfirm={() => { run(asking); }} />
    </Card>
  );
};

export const ScoringSettings = () => {
  const { toast } = useToast();
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [draft, setDraft] = useState(null);
  const [saving, setSaving] = useState(false);
  const file = useRef(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const d = await getScoring();
      setData(d);
      setDraft((current) => current || d.weights);
    } catch (err) {
      setError(err.message);
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  if (error) return <ErrorCard error={error} onRetry={load} />;
  if (!data) return <SkeletonRegion label="Loading scoring"><PanelSkeleton rows={4} /></SkeletonRegion>;

  const manage = data.can_manage;
  const dirty = !same(draft, data.weights);
  const valid = SETS.every(({ id }) => total(draft[id]) === 100);

  const save = async () => {
    setSaving(true);
    try {
      // An emptied box counts as 0, as its total shows
      const weights = Object.fromEntries(SETS.map(({ id, rows }) => [id, Object.fromEntries(rows.map(([k]) => [k, Number(draft[id][k]) || 0]))]));
      const saved = await saveScoring(weights);
      setData((d) => ({ ...d, ...saved }));
      setDraft(saved.weights);
      toast({ title: 'Scoring saved', description: saved.jobs.length ? 'New jobs use it. Existing jobs keep theirs until you re-score them below.' : 'New jobs use it from now on.' });
    } catch (err) {
      toast({ title: 'Could not save', description: err.message, variant: 'destructive' });
    } finally {
      setSaving(false);
    }
  };

  const download = () => {
    const url = URL.createObjectURL(new Blob([toXml(data.weights)], { type: 'application/xml' }));
    const a = document.createElement('a');
    a.href = url;
    a.download = 'hirecert-scoring.xml';
    a.click();
    URL.revokeObjectURL(url);
  };

  const upload = async (e) => {
    const chosen = e.target.files[0];
    e.target.value = ''; // the same file can be chosen again after a fix
    if (!chosen) return;
    try {
      const { weights, ignored } = fromXml(await chosen.text(), draft);
      setDraft(weights);
      toast({ title: 'File loaded, not saved yet', description: `Check the numbers, then save.${ignored.length ? ` Not used: ${ignored.join(', ')}.` : ''}` });
    } catch (err) {
      toast({ title: 'Could not use this file', description: err.message, variant: 'destructive' });
    }
  };

  return (
    <div className="space-y-6">
      {SETS.map((set) => (
        <WeightSet key={set.id} set={set} values={draft[set.id]} disabled={!manage || saving}
          onChange={(key, value) => setDraft((d) => ({ ...d, [set.id]: { ...d[set.id], [key]: value } }))} />
      ))}

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" size="sm" onClick={download}><Download aria-hidden="true" /> Download XML</Button>
          {manage && (
            <>
              <input ref={file} type="file" accept=".xml,text/xml,application/xml" className="hidden" onChange={upload} aria-label="Scoring XML file" />
              <Button variant="secondary" size="sm" onClick={() => file.current.click()} disabled={saving}><Upload aria-hidden="true" /> Load XML</Button>
              <Button variant="ghost" size="sm" onClick={() => setDraft(data.defaults)} disabled={saving || same(draft, data.defaults)}>Use defaults</Button>
            </>
          )}
        </div>
        {manage ? (
          <div className="flex items-center gap-3">
            {dirty && <Button variant="ghost" size="sm" onClick={() => setDraft(data.weights)} disabled={saving}>Undo</Button>}
            <Button onClick={save} disabled={!dirty || !valid || saving}>{saving && <Loader2 className="animate-spin" aria-hidden="true" />} Save</Button>
          </div>
        ) : <p className="text-sm text-ink-3">Only owners and admins can change this.</p>}
      </div>

      {data.jobs.length > 0 && <OtherJobs jobs={data.jobs} blocked={dirty} onDone={load} />}
    </div>
  );
};
