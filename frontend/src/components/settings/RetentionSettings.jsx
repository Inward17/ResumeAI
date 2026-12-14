import React, { useCallback, useEffect, useState } from 'react';
import { Loader2 } from 'lucide-react';
import { useToast } from '../../hooks/use-toast';
import { getRetention, saveRetention, previewRetention } from '../../services/orgService';
import { ConfirmDialog } from '../Modal';
import { Card, CardHeader, Button, Field, Input, Select, RelativeDate } from '../common';
import { SkeletonRegion, PanelSkeleton } from '../ui/skeleton';
import { ErrorCard } from './shared';

const RETENTION_STATUSES = ['Rejected', 'Hired'];

export const RetentionSettings = () => {
  const { toast } = useToast();
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [policy, setPolicy] = useState(null);
  const [preview, setPreview] = useState(null);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);

  const load = useCallback(async () => {
    setError(null);
    try {
      const d = await getRetention();
      setData(d);
      setPolicy(d.policy);
    } catch (err) {
      setError(err.message);
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  if (error) return <ErrorCard error={error} onRetry={load} />;
  if (!data) return <SkeletonRegion label="Loading data retention"><PanelSkeleton rows={3} /></SkeletonRegion>;

  const manage = data.can_manage;
  const dirty = JSON.stringify(policy) !== JSON.stringify(data.policy);
  const update = (changes) => { setPolicy((p) => ({ ...p, ...changes })); setPreview(null); };
  const toggleStatus = (s) => {
    const next = policy.statuses.includes(s) ? policy.statuses.filter((x) => x !== s) : [...policy.statuses, s];
    if (next.length) update({ statuses: next });
  };
  const runPreview = async () => {
    setBusy(true);
    try { setPreview(await previewRetention(policy)); } catch (err) { toast({ title: 'Preview failed', description: err.message, variant: 'destructive' }); } finally { setBusy(false); }
  };
  const save = async () => {
    try {
      await saveRetention(policy);
      toast({ title: 'Retention policy saved', description: policy.enabled ? 'It runs about once an hour.' : 'Nothing will be removed automatically.' });
      await load();
    } catch (err) {
      toast({ title: 'Could not save', description: err.message, variant: 'destructive' });
    }
  };
  const verb = policy.action === 'anonymise' ? 'anonymised' : 'deleted';
  const last = data.last_run;

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader title="Retention policy"
          subtitle="Remove or anonymise candidates some months after they were rejected (or hired). Off by default. Candidates still being screened or with an upcoming interview are skipped until they're not." />
        <div className="space-y-5 p-5">
          <label className="flex items-center gap-2 text-sm text-ink">
            <input type="checkbox" checked={policy.enabled} disabled={!manage} onChange={(e) => update({ enabled: e.target.checked })} />
            Apply this policy automatically
          </label>
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="After (months in a final status)" htmlFor="retention-months">
              <Input id="retention-months" type="number" min={1} max={120} value={policy.months} disabled={!manage}
                onChange={(e) => update({ months: Math.max(1, Math.min(120, Number(e.target.value) || 1)) })} />
            </Field>
            <Field label="Then" htmlFor="retention-action">
              <Select id="retention-action" value={policy.action} disabled={!manage} onChange={(e) => update({ action: e.target.value })}>
                <option value="delete">Delete the candidate</option>
                <option value="anonymise">Anonymise (keep status and scores for reports)</option>
              </Select>
            </Field>
          </div>
          <fieldset>
            <legend className="mb-2 text-sm font-medium text-ink">Final statuses it applies to</legend>
            <div className="flex flex-wrap gap-4">
              {RETENTION_STATUSES.map((s) => (
                <label key={s} className="flex items-center gap-2 text-sm text-ink-2">
                  <input type="checkbox" checked={policy.statuses.includes(s)} disabled={!manage} onChange={() => toggleStatus(s)} /> {s}
                </label>
              ))}
            </div>
          </fieldset>
          {preview && (
            <p className="rounded-md bg-subtle px-3 py-2 text-sm text-ink-2" role="status">
              {preview.candidates === 0
                ? `No candidates would be ${verb} right now.`
                : `${preview.candidates} candidate${preview.candidates === 1 ? '' : 's'} (${preview.applications} application${preview.applications === 1 ? '' : 's'}) would be ${verb} now.`}
              {preview.skipped > 0 && ` ${preview.skipped} more would wait: still being screened or with an upcoming interview.`}
            </p>
          )}
          {last && (
            <p className="text-xs text-ink-3">
              Last run <RelativeDate value={last.at} />: {last.removed} deleted, {last.anonymised} anonymised, {last.skipped} skipped{last.failed ? `, ${last.failed} failed` : ''}.
            </p>
          )}
          {!manage && <p className="text-sm text-ink-3">Only owners and admins can change this.</p>}
        </div>
        {manage && (
          <div className="flex flex-wrap items-center justify-end gap-3 border-t border-line bg-subtle/50 px-5 py-3">
            <Button variant="secondary" onClick={runPreview} disabled={busy}>
              {busy && <Loader2 className="animate-spin" aria-hidden="true" />} Preview
            </Button>
            <Button onClick={() => (policy.enabled ? setConfirming(true) : save())} disabled={!dirty}>Save</Button>
          </div>
        )}
      </Card>
      <ConfirmDialog open={confirming} onOpenChange={setConfirming}
        title="Turn on automatic retention?"
        description={`Candidates matching this policy will be ${verb} automatically, about once an hour. This can't be undone. Use Preview to see how many it affects today.`}
        confirmLabel="Save policy"
        onConfirm={save} />
    </div>
  );
};
