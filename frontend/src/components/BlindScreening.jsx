/** Blind screening for one job: on/off indicator and, for owners and admins, the per-job setting. */
import React, { useEffect, useState } from 'react';
import { EyeOff } from 'lucide-react';
import { useToast } from '../hooks/use-toast';
import { setJobBlindScreening } from '../services/jobService';
import { loadOrg, usePermissions } from '../lib/permissions';
import { Card, CardHeader, Select } from './common';

/** Whether blind screening is on for this job (its own setting, else the workspace's). */
export const useBlindScreening = (job) => {
  const [workspace, setWorkspace] = useState(false);
  useEffect(() => {
    let live = true;
    const refresh = () => loadOrg().then((o) => live && setWorkspace(!!o.blind_screening)).catch(() => {});
    refresh();
    window.addEventListener('resumeai:org', refresh);
    return () => { live = false; window.removeEventListener('resumeai:org', refresh); };
  }, []);
  return { on: job ? (job.blindScreening ?? workspace) : false, workspace };
};

export const BlindScreeningBadge = () => (
  <span className="flex items-center gap-1.5 font-medium text-primary">
    <EyeOff className="h-3.5 w-3.5" aria-hidden="true" />Blind screening on
  </span>
);

const BlindScreening = ({ job, onChange }) => {
  const { toast } = useToast();
  const { can } = usePermissions();
  const { on, workspace } = useBlindScreening(job);
  const [saving, setSaving] = useState(false);
  const value = job.blindScreening == null ? 'default' : job.blindScreening ? 'on' : 'off';

  const change = async (next) => {
    setSaving(true);
    try {
      onChange(await setJobBlindScreening(job.id, next === 'default' ? null : next === 'on'));
      toast({ title: 'Blind screening updated' });
    } catch (err) {
      toast({ title: 'Could not change blind screening', description: err.message, variant: 'destructive' });
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card>
      <CardHeader title="Blind screening" />
      <div className="space-y-3 p-4 text-sm">
        <p className="text-ink-3">
          {on
            ? 'Names, contact details, links, schools and graduation years are hidden until a candidate reaches Interview. Scores are unchanged.'
            : 'Off: everyone on this job sees candidates’ names and details.'}
        </p>
        {can('blind.manage') && (
          <Select aria-label="Blind screening for this job" value={value} disabled={saving}
            onChange={(e) => change(e.target.value)}>
            <option value="default">Workspace setting ({workspace ? 'on' : 'off'})</option>
            <option value="on">On for this job</option>
            <option value="off">Off for this job</option>
          </Select>
        )}
      </div>
    </Card>
  );
};

export default BlindScreening;
