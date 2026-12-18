import React, { useCallback, useEffect, useState } from 'react';
import { Trash2, KeyRound, RefreshCw, AlertTriangle, Loader2 } from 'lucide-react';
import { useToast } from '../../hooks/use-toast';
import { getIntegrations, testIntegration, saveProviderKey, removeProviderKey } from '../../services/orgService';
import { ConfirmDialog } from '../Modal';
import CalendarSettings from '../CalendarSettings';
import { Card, Button, Field, Input, Skeleton, RelativeDate } from '../common';
import { SkeletonRegion } from '../ui/skeleton';
import { ErrorCard, STATUS, SOURCE_TEXT, StatusLine, ProviderDetails } from './shared';

const KeyForm = ({ provider, onSaved, onCancel }) => {
  const { toast } = useToast();
  const [key, setKey] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);
  const id = `key-${provider.id}`;

  const submit = async (e) => {
    e.preventDefault();
    setSaving(true);
    setError(null);
    try {
      await saveProviderKey(provider.id, key.trim());
      toast({ title: `${provider.name} key saved`, description: 'This workspace now uses its own key.' });
      onSaved();
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  };

  return (
    <form onSubmit={submit} className="space-y-3 rounded-md border border-line bg-subtle/50 p-3">
      <Field label={`${provider.name} key`} htmlFor={id} error={error}
        hint="Tested with the provider before it's saved. It's stored encrypted and never shown again.">
        <Input id={id} type="password" autoComplete="off" spellCheck={false} required minLength={8} maxLength={512}
          value={key} onChange={(e) => setKey(e.target.value)} aria-invalid={!!error} />
      </Field>
      <div className="flex flex-wrap gap-2">
        <Button type="submit" size="sm" disabled={saving || key.trim().length < 8}>
          {saving ? <><Loader2 className="animate-spin" aria-hidden="true" /> Testing…</> : 'Test and save'}
        </Button>
        <Button type="button" size="sm" variant="ghost" onClick={onCancel} disabled={saving}>Cancel</Button>
      </div>
    </form>
  );
};

export const IntegrationsSettings = () => {
  const { toast } = useToast();
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [editing, setEditing] = useState(null);
  const [removing, setRemoving] = useState(null);
  const [testing, setTesting] = useState(null);
  const [announce, setAnnounce] = useState('');

  const load = useCallback(async (refresh = false) => {
    setError(null);
    try {
      setData(await getIntegrations(refresh));
    } catch (err) {
      setError(err.message);
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  const test = async (p) => {
    setTesting(p.id);
    setAnnounce(`Testing ${p.name}…`);
    try {
      const row = await testIntegration(p.id);
      setData((d) => ({ ...d, providers: d.providers.map((x) => (x.id === p.id ? { ...x, ...row } : x)) }));
      setAnnounce(`${p.name}: ${(STATUS[row.status] || STATUS.error).text}${row.error ? `. ${row.error}` : ''}`);
    } catch (err) {
      setAnnounce(`${p.name}: test failed. ${err.message}`);
    } finally {
      setTesting(null);
    }
  };

  if (error) return <ErrorCard error={error} onRetry={() => load(true)} />;
  if (!data) {
    return (
      <SkeletonRegion label="Loading integrations" className="space-y-4">
        <Skeleton className="h-4 w-full max-w-xl" />
        {[1, 2, 3].map((i) => (
          <div key={i} className="grid grid-cols-1 gap-4 rounded-lg border border-line bg-surface p-5 md:grid-cols-[14rem_minmax(0,1fr)]" aria-hidden="true">
            <div className="space-y-2"><Skeleton className="h-4 w-24" /><Skeleton className="h-3 w-32" /></div>
            <div className="space-y-2"><Skeleton className="h-3.5 w-3/4" /><Skeleton className="h-8 w-40" /></div>
          </div>
        ))}
      </SkeletonRegion>
    );
  }

  const { canManage, keysEnabled } = data;
  return (
    <div className="space-y-4">
      <CalendarSettings />
      <h2 className="pt-4 text-sm font-semibold text-ink">Service keys</h2>
      <p className="text-sm text-ink-3">
        HireCert runs on the server's keys. A workspace can use its own key for any provider instead; it applies to this
        workspace only, and the daily AI limits still apply.
      </p>
      {!canManage && <p className="text-sm text-ink-3">Only owners and admins can add or remove keys.</p>}
      {canManage && !keysEnabled && (
        <p className="flex items-start gap-2 rounded-md border border-warning/30 bg-warning-soft p-3 text-sm text-warning">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span>Workspace keys aren’t turned on for this HireCert server. Ask whoever runs it to enable them.</span>
        </p>
      )}
      <p className="sr-only" aria-live="polite" role="status">{announce}</p>

      {data.providers.map((p) => {
        const ws = p.workspaceKey;
        return (
          <Card key={p.id} className="overflow-hidden">
            <div className="grid grid-cols-1 gap-4 p-5 md:grid-cols-[14rem_minmax(0,1fr)]">
              <div className="space-y-1">
                <h3 className="text-sm font-medium text-ink">{p.name}</h3>
                <p className="text-xs text-ink-3">{p.purpose}</p>
                <p className="text-xs text-ink-2">
                  {SOURCE_TEXT[p.source]}{p.source === 'workspace' && ws && <> <code className="font-mono">···{ws.last4}</code></>}
                </p>
                {ws && keysEnabled && p.source !== 'workspace' && (
                  <p className="text-xs text-warning">A saved workspace key ···{ws.last4} can't be read (the server secret changed). Replace it.</p>
                )}
                <StatusLine p={p} />
              </div>
              <div className="space-y-3">
                <ProviderDetails p={p} />
                {p.id === 'composio' && (
                  <p className="text-xs text-ink-3">The Gmail account that sends invites is set by whoever runs HireCert, not per workspace.</p>
                )}
                {ws && <p className="text-xs text-ink-3">Workspace key added by {ws.addedBy} · <RelativeDate value={ws.addedAt} /></p>}
                {editing === p.id && (
                  <KeyForm provider={p} onCancel={() => setEditing(null)} onSaved={() => { setEditing(null); load(); }} />
                )}
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2 border-t border-line bg-subtle/50 px-5 py-3">
              <Button size="sm" variant="secondary" onClick={() => test(p)} disabled={testing === p.id}
                aria-label={`Test ${p.name}`}>
                {testing === p.id ? <Loader2 className="animate-spin" aria-hidden="true" /> : <RefreshCw aria-hidden="true" />} Test
              </Button>
              {canManage && keysEnabled && editing !== p.id && (
                <Button size="sm" variant="ghost" onClick={() => setEditing(p.id)} aria-label={`${ws ? 'Replace' : 'Add'} key for ${p.name}`}>
                  <KeyRound aria-hidden="true" /> {ws ? 'Replace' : 'Add key'}
                </Button>
              )}
              {canManage && ws && (
                <Button size="sm" variant="ghost" onClick={() => setRemoving(p)} aria-label={`Remove key for ${p.name}`}>
                  <Trash2 aria-hidden="true" /> Remove
                </Button>
              )}
            </div>
          </Card>
        );
      })}

      <ConfirmDialog open={!!removing} onOpenChange={(o) => !o && setRemoving(null)}
        title={`Remove the ${removing?.name} key?`}
        description="This workspace goes back to the server's key, or to no key if the server has none."
        confirmLabel="Remove key"
        onConfirm={async () => {
          try { await removeProviderKey(removing.id); toast({ title: 'Key removed' }); await load(); } catch (err) { toast({ title: 'Could not remove', description: err.message, variant: 'destructive' }); }
        }} />
    </div>
  );
};

/* ── Plan & usage ──────────────────────────────────────────────────── */
