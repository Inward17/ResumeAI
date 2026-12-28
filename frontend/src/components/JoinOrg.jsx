import React, { useEffect, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { AlertTriangle } from 'lucide-react';
import { Skeleton, SkeletonRegion } from './ui/skeleton';
import { useAuth } from '../hooks/useAuth';
import { useToast } from '../hooks/use-toast';
import { previewInvite, acceptInvite } from '../services/orgService';
import { Card, Button, EmptyState, PageContainer } from './common';

const keysRevokedNote = (n) => (n ? `Your ${n} API key${n === 1 ? ' was' : 's were'} revoked: only owners and admins can hold keys.` : undefined);

/** /join/:token — accept an invitation (the route is behind sign-in, so the invitee signs in first) */
const JoinOrg = () => {
  const { token } = useParams();
  const { user, logout } = useAuth();
  const { toast } = useToast();
  const navigate = useNavigate();
  const [invite, setInvite] = useState(null);
  const [error, setError] = useState(null);
  const [joining, setJoining] = useState(false);

  useEffect(() => {
    previewInvite(token).then(setInvite).catch((err) => setError(err.message));
  }, [token]);

  const join = async () => {
    setJoining(true);
    try {
      const res = await acceptInvite(token);
      toast({ title: `Welcome to ${invite.org_name}`, description: keysRevokedNote(res?.api_keys_revoked) });
      window.dispatchEvent(new Event('resumeai:org'));
      navigate('/dashboard', { replace: true });
    } catch (err) {
      setError(err.message);
      setJoining(false);
    }
  };

  const switchAccount = async () => {
    await logout();
    navigate('/login', { state: { from: { pathname: `/join/${token}` } } });
  };

  return (
    <PageContainer className="flex min-h-full max-w-lg items-center">
      <Card className="w-full min-w-0 [overflow-wrap:anywhere]">
        {error ? (
          <EmptyState heading="h1" icon={AlertTriangle} title="Can't join this workspace" description={error}
            action={<Button variant="secondary" onClick={() => navigate('/dashboard')}>Go to your workspace</Button>} />
        ) : !invite ? (
          <SkeletonRegion label="Loading invitation" className="flex flex-col items-center p-8">
            <Skeleton className="h-3 w-20" />
            <Skeleton className="mt-3 h-9 w-56" />
            <Skeleton className="mt-3 h-4 w-full max-w-xs" />
            <Skeleton className="mt-1.5 h-4 w-48" />
            <Skeleton className="mt-6 h-10 w-full" />
          </SkeletonRegion>
        ) : (
          <div className="p-8 text-center">
            <p className="text-xs font-medium uppercase tracking-[0.08em] text-ink-3">Invitation</p>
            <h1 className="mt-2 font-serif text-4xl leading-tight text-ink">Join {invite.org_name}</h1>
            <p className="mt-2 text-sm text-ink-3">
              {invite.invited_by} invited <span className="text-ink-2">{invite.email}</span> as {invite.role === 'admin' ? 'an admin' : 'a member'}.
              You'll share the workspace's jobs and candidates. Your own workspace stays: switch between them in Settings.
            </p>
            {invite.email_matches ? (
              <Button size="lg" className="mt-6 w-full" onClick={join} disabled={joining}>
                {joining ? 'Joining…' : `Join ${invite.org_name}`}
              </Button>
            ) : !invite.email_verified && user?.email?.toLowerCase() === invite.email ? (
              <div className="mt-6 rounded-md border border-warning/30 bg-warning-soft p-3 text-left text-sm text-warning">
                Verify {invite.email} first: open the link in the verification email we sent, then sign out and back in to accept.
                <Button variant="secondary" size="sm" className="mt-2 w-full" onClick={switchAccount}>Sign out</Button>
              </div>
            ) : (
              <div className="mt-6 rounded-md border border-warning/30 bg-warning-soft p-3 text-left text-sm text-warning">
                You're signed in as {user?.email}. Sign in with {invite.email} to accept.
                <Button variant="secondary" size="sm" className="mt-2 w-full" onClick={switchAccount}>Switch account</Button>
              </div>
            )}
          </div>
        )}
      </Card>
    </PageContainer>
  );
};

export default JoinOrg;
