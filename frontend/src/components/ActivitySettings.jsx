/**
 * Settings > Activity: the workspace audit log (backend: app/routes/activity_routes.py).
 * Owners and admins only (permission audit.view); the API enforces it.
 */
import React, { useCallback, useEffect, useState } from 'react';
import { AlertTriangle, Download, History } from 'lucide-react';
import { useToast } from '../hooks/use-toast';
import { getOrg, getActivity, downloadActivityCsv } from '../services/orgService';
import { ROLE_LABEL } from '../lib/permissions';
import { Card, Button, Field, Input, Select, EmptyState, Tag } from './common';
import { SkeletonRegion, RowsSkeleton } from './ui/skeleton';

const ACTIONS = {
  'candidate.viewed': 'Viewed candidate',
  'candidates.listed': 'Listed candidates',
  'candidate.uploaded': 'Uploaded resumes',
  'candidate.scored': 'Verified and scored',
  'candidate.status_changed': 'Changed status',
  'candidate.deleted': 'Removed candidate',
  'candidate.anonymised': 'Anonymised candidate',
  'candidate.exported': 'Exported candidate data',
  'retention.policy_changed': 'Changed data retention',
  'evaluation.submitted': 'Submitted evaluation',
  'scorecard.submitted': 'Submitted scorecard',
  'cover_letter.attached': 'Attached cover letter',
  'ai.cover_letter_analysis_requested': 'Ran cover letter analysis',
  'ai.project_review_requested': 'Ran project review',
  'job.created': 'Created job',
  'job.updated': 'Edited job',
  'job.deleted': 'Deleted job',
  'job.team_changed': 'Changed hiring team',
  'job.scorecard_updated': 'Edited scorecard template',
  'member.role_changed': 'Changed role',
  'member.removed': 'Removed member',
  'member.left': 'Left workspace',
  'invite.created': 'Invited',
  'invite.revoked': 'Revoked invite',
  'invite.accepted': 'Accepted invite',
  'api_key.created': 'Created API key',
  'api_key.revoked': 'Revoked API key',
  'provider_key.saved': 'Saved provider key',
  'provider_key.removed': 'Removed provider key',
  'slack.connected': 'Connected Slack',
  'slack.updated': 'Changed Slack settings',
  'slack.removed': 'Removed Slack',
  'workspace.renamed': 'Renamed workspace',
  'workspace.owner_changed': 'Transferred ownership',
  'workspace.blind_changed': 'Changed blind screening',
  'workspace.verification_changed': 'Changed when checks run',
  'job.blind_changed': 'Changed blind screening for a job',
  'candidate.revealed': 'Revealed identity',
  'report.exported': 'Exported report',
  'audit.exported': 'Exported activity',
};

const CATEGORIES = [
  { id: 'candidate.', label: 'Candidates (all)' },
  { id: 'job.', label: 'Jobs (all)' },
  { id: 'workspace.', label: 'Workspace settings (all)' },
  { id: 'member.', label: 'Members (all)' },
  { id: 'invite.', label: 'Invites (all)' },
  { id: 'api_key.', label: 'API keys (all)' },
];

const SOURCE = { human: 'Person', ai: 'AI assistant', system: 'Automatic' };

const actorText = (a) => {
  if (a.type === 'ai') return 'HireCert (AI)';
  if (a.type === 'system') return 'HireCert (automatic)';
  if (a.type === 'api_key') return `${a.via === 'mcp' ? 'AI assistant via ' : ''}API key ${a.key_prefix}… (${a.name || a.email || 'creator'})`;
  return a.name || a.email || a.uid;
};

// One short line from the event's details; members and invites are looked up by the API
const detailText = (e) => {
  const d = e.details || {};
  const t = e.target || {};
  switch (e.action) {
    case 'candidate.status_changed':
      return `${d.from || '—'} → ${d.to}${d.source ? ` · ${SOURCE[d.source] || d.source}` : ''}`;
    case 'candidate.uploaded': return `${(d.task_ids || []).length} resume(s)`;
    case 'candidates.listed': return `${(d.candidate_ids || d.candidates || []).length} candidate(s)`;
    case 'job.updated': return (d.fields || []).join(', ');
    case 'job.team_changed': return `${(d.team_uids || []).length} on the team`;
    case 'member.role_changed': return `${t.member}: ${ROLE_LABEL[d.from] || d.from} → ${ROLE_LABEL[d.to] || d.to}`;
    case 'member.removed': case 'member.left': case 'workspace.owner_changed': return t.member;
    case 'invite.created': case 'invite.accepted': return `${t.invite_email || 'Invite'} as ${ROLE_LABEL[d.role] || d.role}`;
    case 'invite.revoked': return t.invite_email || '';
    case 'api_key.created': return `${d.name} (${d.prefix}…)`;
    case 'provider_key.saved': case 'provider_key.removed': return d.provider;
    case 'evaluation.submitted': return d.total_score != null ? `Score ${Math.round(d.total_score)}%` : '';
    case 'scorecard.submitted': return d.recommendation ? `Recommendation: ${d.recommendation}` : '';
    case 'workspace.blind_changed': return d.enabled ? 'On' : 'Off';
    case 'job.blind_changed': return d.enabled == null ? 'Follows the workspace' : d.enabled ? 'On' : 'Off';
    case 'workspace.verification_changed': return d.mode === 'all' ? 'Every resume' : `Role match of ${d.threshold}% or more`;
    case 'report.exported': return d.report;
    case 'audit.exported': return `${d.rows} row(s)`;
    default: return '';
  }
};

// The API sends UTC without a zone; show it in the viewer's time
const when = (value) => {
  const d = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(value) ? value : `${value}Z`);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
};

const EMPTY = { actor: '', action: '', candidateId: '', from: '', to: '' };

const ActivitySettings = () => {
  const { toast } = useToast();
  const [members, setMembers] = useState([]);
  const [draft, setDraft] = useState(EMPTY);
  const [filters, setFilters] = useState(EMPTY);
  const [events, setEvents] = useState(null);
  const [hasMore, setHasMore] = useState(false);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => { getOrg().then((o) => setMembers(o.members || [])).catch(() => {}); }, []);

  const load = useCallback(async (skip = 0) => {
    setError(null);
    setBusy(true);
    try {
      const page = await getActivity(filters, skip);
      setEvents((prev) => (skip ? [...(prev || []), ...page.events] : page.events));
      setHasMore(page.has_more);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }, [filters]);
  useEffect(() => { load(0); }, [load]);

  const exportCsv = async () => {
    try {
      await downloadActivityCsv(filters);
    } catch (err) {
      toast({ title: 'Could not export', description: err.message, variant: 'destructive' });
    }
  };
  const set = (key) => (e) => setDraft((d) => ({ ...d, [key]: e.target.value }));

  return (
    <div className="space-y-6">
      <Card>
        <form className="grid grid-cols-1 gap-3 p-5 sm:grid-cols-2 lg:grid-cols-3"
          onSubmit={(e) => { e.preventDefault(); setFilters(draft); }}>
          <Field label="Who" htmlFor="act-actor">
            <Select id="act-actor" value={draft.actor} onChange={set('actor')}>
              <option value="">Anyone</option>
              {members.map((m) => <option key={m.uid} value={m.uid}>{m.name || m.email}</option>)}
              <option value="api_key">API keys</option>
              <option value="ai">HireCert (AI)</option>
              <option value="system">HireCert (automatic)</option>
            </Select>
          </Field>
          <Field label="What" htmlFor="act-action">
            <Select id="act-action" value={draft.action} onChange={set('action')}>
              <option value="">Any action</option>
              {CATEGORIES.map((c) => <option key={c.id} value={c.id}>{c.label}</option>)}
              {Object.entries(ACTIONS).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
            </Select>
          </Field>
          <Field label="Candidate id" htmlFor="act-candidate" optional>
            <Input id="act-candidate" value={draft.candidateId} onChange={set('candidateId')} maxLength={100} />
          </Field>
          <Field label="From" htmlFor="act-from" optional>
            <Input id="act-from" type="date" value={draft.from} onChange={set('from')} />
          </Field>
          <Field label="To" htmlFor="act-to" optional>
            <Input id="act-to" type="date" value={draft.to} onChange={set('to')} />
          </Field>
          <div className="flex items-end gap-2">
            <Button type="submit" variant="secondary">Apply</Button>
            <Button type="button" variant="ghost" onClick={() => { setDraft(EMPTY); setFilters(EMPTY); }}>Clear</Button>
            <Button type="button" variant="ghost" onClick={exportCsv}><Download aria-hidden="true" /> CSV</Button>
          </div>
        </form>
      </Card>

      {error && (
        <Card>
          <EmptyState icon={AlertTriangle} title="Couldn't load activity" description={error}
            action={<Button variant="secondary" onClick={() => load(0)}>Try again</Button>} />
        </Card>
      )}
      {!error && !events && <SkeletonRegion label="Loading activity"><RowsSkeleton rows={6} /></SkeletonRegion>}
      {!error && events?.length === 0 && (
        <Card><EmptyState icon={History} title="No activity found" description="Nothing matches these filters yet." /></Card>
      )}
      {!error && events?.length > 0 && (
        <Card>
          <ul className="divide-y divide-line">
            {events.map((e) => {
              const t = e.target || {};
              return (
                <li key={e.id} className="space-y-1 px-5 py-3 text-sm [overflow-wrap:anywhere]">
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                    <span className="font-medium text-ink">{ACTIONS[e.action] || e.action}</span>
                    {e.actor.role && <Tag>{ROLE_LABEL[e.actor.role] || e.actor.role}</Tag>}
                    <time className="ml-auto text-xs tabular-nums text-ink-3" dateTime={e.at}>{when(e.at)}</time>
                  </div>
                  <p className="text-ink-2">
                    {actorText(e.actor)}
                    {t.candidate_id && <> · {t.candidate_name}</>}
                    {t.job_id && <> · {t.job_title}</>}
                  </p>
                  {detailText(e) && <p className="text-ink-3">{detailText(e)}</p>}
                </li>
              );
            })}
          </ul>
          {hasMore && (
            <div className="border-t border-line p-3 text-center">
              <Button variant="ghost" size="sm" disabled={busy} onClick={() => load(events.length)}>Load more</Button>
            </div>
          )}
        </Card>
      )}
    </div>
  );
};

export default ActivitySettings;
