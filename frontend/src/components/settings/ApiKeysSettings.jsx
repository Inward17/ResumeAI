import React, { useCallback, useEffect, useState } from 'react';
import { Copy, Check, KeyRound } from 'lucide-react';
import { useToast } from '../../hooks/use-toast';
import { getOrg, listApiKeys, createApiKey, revokeApiKey } from '../../services/orgService';
import { ConfirmDialog } from '../Modal';
import { API_BASE_URL } from '../../services/api';
import { Card, CardHeader, Button, Field, Input, EmptyState, RelativeDate } from '../common';
import { SkeletonRegion, RowsSkeleton } from '../ui/skeleton';
import { useCopy, ErrorCard } from './shared';

const MCP_URL = `${API_BASE_URL}/mcp`;

const McpConnect = ({ copy, copied }) => (
  <Card>
    <CardHeader title="Connect an AI assistant (MCP)"
      subtitle="Let Claude, Cursor or another MCP client read jobs and candidates and change candidate statuses. Use a workspace API key; it acts with Recruiter rights in this workspace." />
    <div className="space-y-3 p-5">
      <div className="flex items-center gap-2">
        <code className="min-w-0 flex-1 truncate rounded bg-subtle px-2 py-1.5 font-mono text-xs text-ink">{MCP_URL}</code>
        <Button size="sm" variant="secondary" onClick={() => copy(MCP_URL, 'mcp')}>
          {copied === 'mcp' ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />} {copied === 'mcp' ? 'Copied' : 'Copy URL'}
        </Button>
      </div>
      <p className="text-xs text-ink-3">Claude Code</p>
      <pre tabIndex={0} role="region" aria-label="Example" className="overflow-x-auto rounded-md bg-subtle px-3 py-2.5 text-xs leading-relaxed text-ink-2">
{`claude mcp add --transport http resumeai ${MCP_URL} \\
  --header "Authorization: Bearer rai_…"`}
      </pre>
      <p className="text-xs text-ink-3">Other clients (JSON config)</p>
      <pre tabIndex={0} role="region" aria-label="Example" className="overflow-x-auto rounded-md bg-subtle px-3 py-2.5 text-xs leading-relaxed text-ink-2">
{JSON.stringify({ mcpServers: { resumeai: { type: 'http', url: MCP_URL, headers: { Authorization: 'Bearer rai_…' } } } }, null, 2)}
      </pre>
    </div>
  </Card>
);

export const ApiKeysSettings = () => {
  const { toast } = useToast();
  const { copy, copied } = useCopy();
  const [keys, setKeys] = useState(null);
  const [error, setError] = useState(null);
  const [name, setName] = useState('');
  const [creating, setCreating] = useState(false);
  const [newKey, setNewKey] = useState(null);
  const [revoking, setRevoking] = useState(null);
  const [canManage, setCanManage] = useState(false);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [list, org] = await Promise.all([listApiKeys(), getOrg()]);
      setKeys(list);
      setCanManage(org.role === 'owner' || org.role === 'admin');
    } catch (err) {
      setError(err.message);
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  const create = async (e) => {
    e.preventDefault();
    setCreating(true);
    try {
      setNewKey(await createApiKey(name.trim()));
      setName('');
      await load();
    } catch (err) {
      toast({ title: 'Could not create key', description: err.message, variant: 'destructive' });
    } finally {
      setCreating(false);
    }
  };

  if (error) return <ErrorCard error={error} onRetry={load} />;

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader title="Workspace API keys" subtitle="Call the HireCert API from your own tools. A key acts as the person who created it, inside this workspace." />
        <div className="space-y-4 p-5">
          <pre tabIndex={0} role="region" aria-label="Example" className="overflow-x-auto rounded-md bg-subtle px-3 py-2.5 text-xs leading-relaxed text-ink-2">
{`curl ${API_BASE_URL}/api/jobs \\
  -H "Authorization: Bearer rai_…"`}
          </pre>
          {canManage ? (
            <form onSubmit={create} className="flex flex-col gap-3 sm:flex-row sm:items-end">
              <Field label="Key name" htmlFor="key-name" className="flex-1">
                <Input id="key-name" required maxLength={60} placeholder="e.g. ATS sync" value={name} onChange={(e) => setName(e.target.value)} />
              </Field>
              <Button type="submit" disabled={creating || !name.trim()}><KeyRound aria-hidden="true" /> {creating ? 'Creating…' : 'Create key'}</Button>
            </form>
          ) : <p className="text-sm text-ink-3">Only owners and admins can create or revoke keys.</p>}

          {newKey && (
            <div className="rounded-md border border-warning/30 bg-warning-soft p-3">
              <p className="text-sm font-medium text-warning">Copy “{newKey.name}” now — it won’t be shown again.</p>
              <div className="mt-2 flex items-center gap-2">
                <code className="min-w-0 flex-1 truncate rounded bg-surface px-2 py-1 font-mono text-xs text-ink">{newKey.key}</code>
                <Button size="sm" variant="secondary" onClick={() => copy(newKey.key, 'new')}>
                  {copied === 'new' ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />} {copied === 'new' ? 'Copied' : 'Copy'}
                </Button>
              </div>
            </div>
          )}
        </div>
      </Card>

      <McpConnect copy={copy} copied={copied} />

      <Card className="overflow-hidden">
        <CardHeader title="Active keys" />
        {!keys ? <SkeletonRegion label="Loading API keys"><RowsSkeleton rows={2} /></SkeletonRegion> : keys.length === 0 ? (
          <EmptyState icon={KeyRound} title="No API keys yet" description="Keys you create appear here." className="py-8" />
        ) : (
          <ul className="divide-y divide-line">
            {keys.map((k) => (
              <li key={k.id} className="flex items-center gap-3 px-5 py-3">
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-medium text-ink">{k.name}</p>
                  <p className="text-xs text-ink-3">
                    <code className="font-mono">{k.prefix}…</code> · created by {k.created_by} · <RelativeDate value={k.created_at} /> ·{' '}
                    {k.last_used_at ? <>last used <RelativeDate value={k.last_used_at} /></> : 'never used'}
                  </p>
                </div>
                {canManage && <Button size="sm" variant="ghost" onClick={() => setRevoking(k)}>Revoke</Button>}
              </li>
            ))}
          </ul>
        )}
      </Card>

      <ConfirmDialog open={!!revoking} onOpenChange={(o) => !o && setRevoking(null)}
        title={`Revoke “${revoking?.name}”?`} description="Anything using this key stops working immediately. This can't be undone."
        confirmLabel="Revoke key"
        onConfirm={async () => {
          try { await revokeApiKey(revoking.id); if (newKey?.id === revoking.id) setNewKey(null); toast({ title: 'Key revoked' }); await load(); } catch (err) { toast({ title: 'Could not revoke', description: err.message, variant: 'destructive' }); }
        }} />
    </div>
  );
};

/* ── Provider status (shared by AI and Integrations) ───────────────── */
