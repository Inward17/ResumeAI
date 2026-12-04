import React, { useEffect, useState } from 'react';
import { Loader2, MailWarning } from 'lucide-react';
import { useAuth } from '../../hooks/useAuth';
import { useToast } from '../../hooks/use-toast';
import { Button } from '../common';

const COOLDOWN_SECONDS = 60;

/** Email/password accounts can't run uploads or AI checks until the address is verified (backend: 403) */
const VerifyEmailBanner = () => {
  const { user, resendVerification, refreshVerification } = useAuth();
  const { toast } = useToast();
  const [cooldown, setCooldown] = useState(0);
  const [busy, setBusy] = useState(null);

  useEffect(() => {
    if (!cooldown) return undefined;
    const timer = setTimeout(() => setCooldown((s) => s - 1), 1000);
    return () => clearTimeout(timer);
  }, [cooldown]);

  // Google sign-ins and the local dev user are already verified
  if (!user || user.emailVerified !== false) return null;

  const resend = async () => {
    setBusy('resend');
    const result = await resendVerification();
    setBusy(null);
    if (result.success) {
      setCooldown(COOLDOWN_SECONDS);
      toast({ title: 'Verification email sent', description: `Check ${user.email}, including spam.` });
    } else {
      toast({ title: 'Could not send the email', description: result.error, variant: 'destructive' });
    }
  };

  const refresh = async () => {
    setBusy('refresh');
    const result = await refreshVerification();
    setBusy(null);
    if (!result.success) toast({ title: 'Could not check', description: result.error, variant: 'destructive' });
    else if (result.verified) toast({ title: 'Email verified', description: 'AI screening is now available.' });
    else toast({ title: 'Not verified yet', description: 'Open the link in the email we sent, then try again.' });
  };

  return (
    <div role="status" className="flex flex-col gap-3 border-b border-warning/25 bg-warning-soft px-4 py-3 text-sm text-ink sm:flex-row sm:items-center sm:justify-between">
      <p className="flex items-start gap-2">
        <MailWarning className="mt-0.5 h-4 w-4 shrink-0 text-warning" aria-hidden="true" />
        <span>
          Verify your email address before using AI screening features. We sent a link to <strong className="break-all">{user.email}</strong>.
          Resume uploads and AI checks stay off until then.
        </span>
      </p>
      <div className="flex shrink-0 flex-wrap gap-2">
        <Button variant="secondary" size="sm" onClick={resend} disabled={busy !== null || cooldown > 0}>
          {busy === 'resend' && <Loader2 className="animate-spin" aria-hidden="true" />}
          {cooldown > 0 ? `Resend in ${cooldown}s` : 'Resend verification email'}
        </Button>
        <Button size="sm" onClick={refresh} disabled={busy !== null}>
          {busy === 'refresh' && <Loader2 className="animate-spin" aria-hidden="true" />}
          I've verified, refresh
        </Button>
      </div>
    </div>
  );
};

export default VerifyEmailBanner;
