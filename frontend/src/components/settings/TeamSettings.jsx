import React, { useCallback, useEffect, useState } from 'react';
import { Copy, Check, Mail, Link2, Trash2, MoreHorizontal, LogOut, Loader2 } from 'lucide-react';
import { useToast } from '../../hooks/use-toast';
import { cn } from '../../lib/utils';
import { getOrg, renameOrg, deleteWorkspace, setBlindScreening, setVerificationSettings, changeMemberRole, removeMember, inviteMember, revokeInvite, switchWorkspace, transferOwnership } from '../../services/orgService';
import { ConfirmDialog } from '../Modal';
import { ROLE_LABEL, ASSIGNABLE_ROLES } from '../../lib/permissions';
import { Card, CardHeader, Button, IconButton, Field, Input, Select, Initials, Menu, formatDate } from '../common';
import { SkeletonRegion, PanelSkeleton } from '../ui/skeleton';
import { useCopy, ErrorCard } from './shared';

/** When GitHub, LinkedIn and web checks run: on every upload, or only for shortlisted candidates. */
const VerificationCard = ({ settings = { mode: 'all', threshold: 60 }, manager, onSave }) => {
  const [mode, setMode] = useState(settings.mode);
  const [threshold, setThreshold] = useState(String(settings.threshold));
  useEffect(() => { setMode(settings.mode); setThreshold(String(settings.threshold)); }, [settings.mode, settings.threshold]);
  const value = Number(threshold);
  const valid = Number.isInteger(value) && value >= 0 && value <= 100;
  const changed = mode !== settings.mode || value !== settings.threshold;
  return (
    <Card>
      <CardHeader title="Verification" subtitle="GitHub, LinkedIn and web checks cost time and paid lookups. Choose when they run." />
      <form className="space-y-4 p-5" onSubmit={(e) => { e.preventDefault(); if (valid) onSave(mode, value); }}>
        <Field label="Run the checks" htmlFor="verify-mode">
          <Select id="verify-mode" value={mode} onChange={(e) => setMode(e.target.value)} disabled={!manager}>
            <option value="all">For every uploaded resume</option>
            <option value="shortlist">Only for shortlisted candidates</option>
          </Select>
        </Field>
        {mode === 'shortlist' && (
          <Field label="Shortlist at role match of (%)" htmlFor="verify-threshold">
            <Input id="verify-threshold" type="number" inputMode="numeric" min={0} max={100} className="w-28"
              value={threshold} onChange={(e) => setThreshold(e.target.value)} disabled={!manager} aria-describedby="verify-help" />
          </Field>
        )}
        <p id="verify-help" className="text-xs leading-relaxed text-ink-3">
          {mode === 'shortlist'
            ? 'Every resume is still parsed and scored against the job. Candidates at or above this role match, with no required skill missing, are checked automatically; for the rest, credibility shows "Not checked yet" until someone clicks Verify.'
            : 'Every resume is checked as soon as it is uploaded.'}
        </p>
        {manager && <Button type="submit" variant="secondary" disabled={!valid || !changed}>Save</Button>}
      </form>
    </Card>
  );
};

export const TeamSettings = () => {
  const { toast } = useToast();
  const { copy, copied } = useCopy();
  const [org, setOrg] = useState(null);
  const [error, setError] = useState(null);
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [role, setRole] = useState('member');
  const [sending, setSending] = useState(false);
  const [lastInvite, setLastInvite] = useState(null);
  const [confirm, setConfirm] = useState(null); // { title, description, label, run, requireText }

  const load = useCallback(async () => {
    setError(null);
    try {
      const data = await getOrg();
      setOrg(data);
      setName(data.name);
    } catch (err) {
      setError(err.message);
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  if (error) return <ErrorCard error={error} onRetry={load} />;
  if (!org) return <SkeletonRegion label="Loading workspace" className="space-y-4"><PanelSkeleton rows={2} /><PanelSkeleton rows={4} avatar /></SkeletonRegion>;

  const manager = org.role === 'owner' || org.role === 'admin';
  const run = (fn, success) => async (...args) => {
    try {
      const res = await fn(...args);
      if (success) toast(typeof success === 'function' ? success(res) : { title: success });
      window.dispatchEvent(new Event('resumeai:org'));
      await load();
    } catch (err) {
      toast({ title: 'Something went wrong', description: err.message, variant: 'destructive' });
    }
  };

  const sendInvite = async (e) => {
    e.preventDefault();
    setSending(true);
    try {
      const invite = await inviteMember(email.trim(), role);
      setLastInvite(invite);
      setEmail('');
      toast(invite.email_sent
        ? { title: 'Invitation sent', description: `${invite.email} will get an email with a join link.` }
        : { title: 'Invitation created', description: `${invite.email_error || 'The email wasn’t sent.'} Share the link yourself.` });
      await load();
    } catch (err) {
      toast({ title: 'Could not invite', description: err.message, variant: 'destructive' });
    } finally {
      setSending(false);
    }
  };

  // Links are shown once (only a hash is stored), so an older invite gets a new link, which replaces it
  const newLink = async (inv) => {
    try {
      const invite = await inviteMember(inv.email, inv.role);
      setLastInvite(invite);
      copy(invite.join_url, invite.email);
      toast({ title: 'New invitation link', description: `Earlier links for ${invite.email} no longer work.` });
      await load();
    } catch (err) {
      toast({ title: 'Could not make a new link', description: err.message, variant: 'destructive' });
    }
  };

  const switchTo = async (id) => {
    try {
      await switchWorkspace(id);
      window.location.assign(`${import.meta.env.BASE_URL}dashboard`); // every page holds the old workspace's data
    } catch (err) {
      toast({ title: 'Could not switch', description: err.message, variant: 'destructive' });
    }
  };

  return (
    <div className="space-y-6">
      {org.workspaces?.length > 1 && (
        <Card>
          <CardHeader title="Your workspaces" subtitle="You work in one at a time. Each keeps its own jobs and candidates." />
          <ul className="divide-y divide-line">
            {org.workspaces.map((w) => (
              <li key={w.id} className="flex items-center gap-3 px-5 py-3">
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-medium text-ink">{w.name}</p>
                  <p className="text-xs text-ink-3">{ROLE_LABEL[w.role]}</p>
                </div>
                {w.id === org.id ? <span className="text-sm text-ink-3">Current</span>
                  : <Button size="sm" variant="secondary" onClick={() => switchTo(w.id)} aria-label={`Switch to ${w.name}`}>Switch</Button>}
              </li>
            ))}
          </ul>
        </Card>
      )}

      <Card>
        <CardHeader title="Workspace" subtitle="Everyone in the workspace shares its jobs and candidates." />
        <form className="flex flex-col gap-3 p-5 sm:flex-row sm:items-end"
          onSubmit={(e) => { e.preventDefault(); run(() => renameOrg(name.trim()), 'Workspace renamed')(); }}>
          <Field label="Workspace name" htmlFor="org-name" className="flex-1">
            <Input id="org-name" value={name} onChange={(e) => setName(e.target.value)} disabled={!manager} maxLength={80} />
          </Field>
          {manager && <Button type="submit" variant="secondary" disabled={!name.trim() || name.trim() === org.name}>Save</Button>}
        </form>
      </Card>

      <Card>
        <CardHeader title="Blind screening"
          subtitle="Hide candidates' names, contact details, links, schools and graduation years until they reach Interview. Scores don't change." />
        <div className="p-5 text-sm">
          {manager ? (
            <label className="flex cursor-pointer items-start gap-3">
              <input type="checkbox" className="mt-0.5 h-4 w-4 accent-primary" checked={!!org.blind_screening}
                onChange={(e) => run(() => setBlindScreening(e.target.checked),
                  e.target.checked ? 'Blind screening is on' : 'Blind screening is off')()} />
              <span>
                <span className="block text-ink">Use blind screening for every job</span>
                <span className="block text-ink-3">Each job can override this. Owners and admins can reveal a candidate early; the reveal is recorded.</span>
              </span>
            </label>
          ) : (
            <p className="text-ink-3">Blind screening is {org.blind_screening ? 'on' : 'off'} for this workspace. Owners and admins can change it.</p>
          )}
        </div>
      </Card>

      <VerificationCard settings={org.verification} manager={manager}
        onSave={(mode, threshold) => run(() => setVerificationSettings(mode, threshold), 'Verification setting saved')()} />

      {manager && (
        <Card>
          <CardHeader title="Invite people" subtitle={org.email_delivery
            ? 'They get an email with a link to join. You can also copy the link.'
            : 'Email sending isn’t set up yet, so you’ll get a link to share.'} />
          <form onSubmit={sendInvite} className="grid grid-cols-1 gap-3 p-5 sm:grid-cols-[minmax(0,1fr)_11rem_auto] sm:items-end">
            <Field label="Email" htmlFor="invite-email">
              <Input id="invite-email" type="email" required placeholder="colleague@company.com" autoComplete="off"
                value={email} onChange={(e) => setEmail(e.target.value)} />
            </Field>
            <Field label="Role" htmlFor="invite-role">
              <Select id="invite-role" value={role} onChange={(e) => setRole(e.target.value)} aria-describedby="invite-role-help">
                {ASSIGNABLE_ROLES.map((r) => <option key={r.id} value={r.id}>{ROLE_LABEL[r.id]}</option>)}
              </Select>
            </Field>
            <Button type="submit" disabled={sending || !email.trim()}>
              {sending ? <Loader2 className="animate-spin" aria-hidden="true" /> : <Mail aria-hidden="true" />}
              {sending ? 'Sending…' : 'Send invite'}
            </Button>
          </form>
          <dl id="invite-role-help" className="-mt-2 space-y-1 px-5 pb-4 text-xs text-ink-3">
            {ASSIGNABLE_ROLES.map((r) => (
              <div key={r.id} className={cn('flex gap-1.5', r.id === role && 'text-ink-2')}>
                <dt className="shrink-0 font-medium">{ROLE_LABEL[r.id]}:</dt><dd>{r.description}</dd>
              </div>
            ))}
          </dl>
          {lastInvite && (
            <div className={cn('mx-5 mb-5 rounded-md border p-3 text-sm',
              lastInvite.email_sent ? 'border-success/30 bg-success-soft' : 'border-warning/30 bg-warning-soft')}>
              <p className={cn('font-medium', lastInvite.email_sent ? 'text-success' : 'text-warning')}>
                {lastInvite.email_sent ? `Email sent to ${lastInvite.email}` : `Email not sent to ${lastInvite.email}`}
              </p>
              {!lastInvite.email_sent && lastInvite.email_error && <p className="mt-0.5 text-xs text-ink-2">{lastInvite.email_error}</p>}
              <div className="mt-2 flex items-center gap-2">
                <code className="min-w-0 flex-1 truncate rounded bg-surface px-2 py-1 text-xs text-ink-2">{lastInvite.join_url}</code>
                <Button size="sm" variant="secondary" onClick={() => copy(lastInvite.join_url, 'last')}>
                  {copied === 'last' ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />} {copied === 'last' ? 'Copied' : 'Copy link'}
                </Button>
              </div>
            </div>
          )}
        </Card>
      )}

      <Card>
        <CardHeader title="Members" subtitle={`${org.members.length} ${org.members.length === 1 ? 'person' : 'people'}`} />
        <ul className="divide-y divide-line">
          {org.members.map((m) => {
            const self = m.uid === org.me;
            const actions = [];
            if (self && m.role !== 'owner') {
              actions.push({ label: 'Leave workspace', Icon: LogOut, danger: true,
                onSelect: () => setConfirm({ title: 'Leave this workspace?', description: 'You’ll lose access to its jobs and candidates until someone invites you again.', label: 'Leave', run: () => removeMember(m.uid).then(() => window.location.assign(`${import.meta.env.BASE_URL}dashboard`)) }) });
            } else if (manager && !self && m.role !== 'owner') {
              ASSIGNABLE_ROLES.filter((r) => r.id !== m.role).forEach((r) => actions.push({
                label: `Make ${ROLE_LABEL[r.id].toLowerCase()}`, onSelect: run(() => changeMemberRole(m.uid, r.id), (res) => ({ title: 'Role updated',
                  description: res?.api_keys_revoked ? `Their ${res.api_keys_revoked} API key${res.api_keys_revoked === 1 ? ' was' : 's were'} revoked: only owners and admins can hold keys.` : undefined })),
              }));
              if (org.role === 'owner') {
                actions.push({ label: 'Make owner', onSelect: () => setConfirm({ title: `Make ${m.name || m.email} the owner?`,
                  description: 'They get full control, including deleting the workspace. You become an admin, and only they can change that back.',
                  label: 'Make owner', run: run(() => transferOwnership(m.uid), 'Ownership transferred') }) });
              }
              actions.push({ separator: true });
              actions.push({ label: 'Remove from workspace', Icon: Trash2, danger: true,
                onSelect: () => setConfirm({ title: `Remove ${m.name || m.email}?`, description: 'They lose access to every job in this workspace. You can invite them again later.', label: 'Remove', run: run(() => removeMember(m.uid), 'Member removed') }) });
            }
            return (
              <li key={m.uid} className="flex items-center gap-3 px-5 py-3">
                {m.picture ? <img src={m.picture} alt="" referrerPolicy="no-referrer" className="h-9 w-9 rounded-full object-cover" />
                  : <Initials name={m.name || m.email} />}
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-medium text-ink">{m.name || m.email}{self && <span className="ml-1.5 font-normal text-ink-3">(you)</span>}</p>
                  <p className="truncate text-xs text-ink-3">{m.email}</p>
                </div>
                <span className="text-sm text-ink-2">{ROLE_LABEL[m.role]}</span>
                {actions.length > 0 ? (
                  <Menu label={`Actions for ${m.email}`} items={actions}
                    trigger={<IconButton label={`Actions for ${m.email}`}><MoreHorizontal aria-hidden="true" /></IconButton>} />
                ) : <span className="w-8" />}
              </li>
            );
          })}
        </ul>
      </Card>

      {manager && org.invites.length > 0 && (
        <Card className="overflow-hidden">
          <CardHeader title="Pending invitations" />
          <ul className="divide-y divide-line">
            {org.invites.map((inv) => (
              <li key={inv.id} className="flex flex-col gap-2 px-5 py-3 sm:flex-row sm:items-center">
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-medium text-ink">{inv.email}</p>
                  <p className="text-xs text-ink-3">
                    {ROLE_LABEL[inv.role]} · {inv.email_sent ? 'Emailed' : 'Link only'} · invited by {inv.invited_by} · expires {formatDate(inv.expires_at)}
                  </p>
                </div>
                <div className="flex gap-2">
                  <Button size="sm" variant="secondary" onClick={() => newLink(inv)}>
                    {copied === inv.email ? <Check aria-hidden="true" /> : <Link2 aria-hidden="true" />} {copied === inv.email ? 'Copied' : 'New link'}
                  </Button>
                  <Button size="sm" variant="ghost" onClick={run(() => revokeInvite(inv.id), 'Invitation revoked')}>Revoke</Button>
                </div>
              </li>
            ))}
          </ul>
        </Card>
      )}

      {org.role === 'owner' && (
        <Card className="border-danger/40">
          <CardHeader title="Delete workspace" subtitle="Permanently delete this workspace with every job, candidate, resume, evaluation, interview, invite, API key, integration and its activity log." />
          <div className="flex flex-col gap-3 p-5 sm:flex-row sm:items-center sm:justify-between">
            <p className="text-sm text-ink-3">This can't be undone. Cancel upcoming interviews first, and wait for screening to finish.</p>
            <Button variant="danger-outline" className="shrink-0" onClick={() => setConfirm({
              title: `Delete ${org.name}?`,
              description: 'Everything in this workspace is deleted for every member, permanently. Download anything you need first.',
              label: 'Delete workspace',
              requireText: org.name,
              run: run(() => deleteWorkspace(org.name), 'Workspace deleted'),
            })}><Trash2 aria-hidden="true" /> Delete workspace</Button>
          </div>
        </Card>
      )}

      <ConfirmDialog open={!!confirm} onOpenChange={(o) => !o && setConfirm(null)}
        title={confirm?.title} description={confirm?.description} confirmLabel={confirm?.label}
        requireText={confirm?.requireText} onConfirm={() => confirm.run()} />
    </div>
  );
};

/* ── API keys ──────────────────────────────────────────────────────── */
