import React, { useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { Shield, LogOut, Download, Trash2 } from 'lucide-react';
import { useAuth } from '../hooks/useAuth';
import { useToast } from '../hooks/use-toast';
import { UserAvatar } from './Sidebar';
import { Card, CardHeader, PageContainer, PageHeader, Button, Field, Input, ComingSoon, formatDate } from './common';
import { ConfirmDialog } from './Modal';
import { deleteMyAccount, downloadMyData } from '../services/orgService';

// Firebase only deletes a sign-in that is a few minutes old: ask for a fresh one before deleting any data
const RECENT_SIGN_IN_MS = 4 * 60 * 1000;

const PROVIDER_LABELS = { 'google.com': 'Google', password: 'Email and password' };

const Row = ({ label, children }) => (
  <div className="flex flex-col gap-1 px-5 py-3 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
    <dt className="text-sm text-ink-3">{label}</dt>
    <dd className="text-sm font-medium text-ink">{children}</dd>
  </div>
);

const Profile = () => {
  const { user, updateDisplayName, resetPassword, logout, deleteSignIn } = useAuth();
  const { toast } = useToast();
  const navigate = useNavigate();
  const [name, setName] = useState(user?.displayName || '');
  const [saving, setSaving] = useState(false);
  const [sendingReset, setSendingReset] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [deleting, setDeleting] = useState(false);

  const providers = (user?.providerData || []).map((p) => p.providerId);
  const hasPassword = providers.includes('password');
  const displayName = user?.displayName || user?.email?.split('@')[0] || 'Your account';
  const nameChanged = name.trim() && name.trim() !== (user?.displayName || '');

  const handleSaveName = async (e) => {
    e.preventDefault();
    if (!nameChanged) return;
    setSaving(true);
    const result = await updateDisplayName(name.trim());
    setSaving(false);
    toast(result.success
      ? { title: 'Name updated' }
      : { title: 'Could not update name', description: result.error, variant: 'destructive' });
  };

  const handleResetPassword = async () => {
    setSendingReset(true);
    const result = await resetPassword(user.email);
    setSendingReset(false);
    toast(result.success
      ? { title: 'Password reset email sent', description: `Check ${user.email} for a link to set a new password.` }
      : { title: 'Could not send reset email', description: result.error, variant: 'destructive' });
  };

  const handleExport = async () => {
    setExporting(true);
    try {
      await downloadMyData();
    } catch (e) {
      toast({ title: 'Could not export your data', description: e.message, variant: 'destructive' });
    } finally {
      setExporting(false);
    }
  };

  const signInAge = Date.now() - new Date(user?.metadata?.lastSignInTime || 0).getTime();
  const startDelete = () => {
    if (user?.metadata?.lastSignInTime && signInAge > RECENT_SIGN_IN_MS) {
      toast({ title: 'Sign in again first', description: 'For your security, log out and sign in again, then delete your account within a few minutes.' });
      return;
    }
    setDeleting(true);
  };

  const handleDelete = async () => {
    try {
      await deleteMyAccount();
    } catch (e) {
      toast({ title: 'Could not delete your account', description: e.message, variant: 'destructive' });
      return;
    }
    const result = await deleteSignIn();
    if (!result.success) {
      toast({
        title: 'Your data is deleted; your sign-in is not',
        description: 'Sign in again and delete your account once more to remove the sign-in too.',
        variant: 'destructive',
      });
    } else {
      toast({ title: 'Account deleted' });
    }
    navigate('/');
  };

  const handleLogout = async () => {
    const result = await logout();
    if (result.success) navigate('/login');
  };

  return (
    <PageContainer className="max-w-3xl">
      <PageHeader title="Your account" description="Your profile and sign-in settings." />

      <div className="space-y-6">
        <Card>
          <CardHeader title="Profile" />
          <form onSubmit={handleSaveName}>
            <div className="space-y-5 p-5">
              <div className="flex items-center gap-4">
                <UserAvatar user={user} className="h-12 w-12 text-base" />
                <div className="min-w-0">
                  <p className="truncate font-medium text-ink">{displayName}</p>
                  <p className="truncate text-sm text-ink-3">{user?.email}</p>
                </div>
              </div>
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <Field label="Full name" htmlFor="display-name">
                  <Input id="display-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="Your name" autoComplete="name" />
                </Field>
                <Field label="Email" htmlFor="email" hint="Your sign-in email can't be changed here.">
                  <Input id="email" value={user?.email || ''} disabled />
                </Field>
              </div>
            </div>
            <div className="flex justify-end border-t border-line bg-subtle/50 px-5 py-3">
              <Button type="submit" disabled={!nameChanged || saving}>{saving ? 'Saving…' : 'Save name'}</Button>
            </div>
          </form>
        </Card>

        <Card>
          <CardHeader title="Sign-in & security" />
          <dl className="divide-y divide-line">
            <Row label="Sign-in method">{providers.map((p) => PROVIDER_LABELS[p] || p).join(', ') || '—'}</Row>
            <Row label="Password">
              {hasPassword ? (
                <Button variant="secondary" size="sm" onClick={handleResetPassword} disabled={sendingReset}>
                  {sendingReset ? 'Sending…' : 'Email me a reset link'}
                </Button>
              ) : <span className="font-normal text-ink-3">Managed by your Google account</span>}
            </Row>
            <Row label="Two-factor authentication"><ComingSoon /></Row>
            <Row label="Account created">{formatDate(user?.metadata?.creationTime)}</Row>
            <Row label="Last sign-in">{formatDate(user?.metadata?.lastSignInTime)}</Row>
          </dl>
          <p className="flex items-start gap-2 border-t border-line px-5 py-3 text-xs text-ink-3">
            <Shield className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            Jobs and candidates are shared only with members of your workspace. Every request to the API is verified with your sign-in token.
          </p>
        </Card>

        <Card>
          <CardHeader title="Notifications" action={<ComingSoon />} />
          <p className="p-5 text-sm text-ink-3">
            Email alerts when screening finishes or candidates are shortlisted. Until then, progress is shown live on each job&apos;s pipeline.
          </p>
        </Card>

        <Card>
          <CardHeader title="Your data" />
          <div className="divide-y divide-line">
            <div className="flex flex-col gap-3 p-5 sm:flex-row sm:items-center sm:justify-between">
              <div>
                <p className="text-sm font-medium text-ink">Download my data</p>
                <p className="text-sm text-ink-3">Your account, workspace memberships, API keys, connections, invites you sent and your activity, as JSON.</p>
              </div>
              <Button variant="secondary" onClick={handleExport} disabled={exporting}>
                <Download aria-hidden="true" /> {exporting ? 'Preparing…' : 'Download'}
              </Button>
            </div>
            <div className="flex flex-col gap-3 p-5 sm:flex-row sm:items-center sm:justify-between">
              <div>
                <p className="text-sm font-medium text-ink">Delete account</p>
                <p className="text-sm text-ink-3">Permanently delete your account and sign-in.</p>
              </div>
              <Button variant="danger-outline" onClick={startDelete}><Trash2 aria-hidden="true" /> Delete account</Button>
            </div>
          </div>
          <p className="border-t border-line px-5 py-3 text-xs text-ink-3">
            How we handle data: <Link to="/privacy" className="underline hover:text-ink">Privacy notice</Link> and{' '}
            <Link to="/terms" className="underline hover:text-ink">Terms</Link>.
          </p>
        </Card>

        <Card className="flex flex-col gap-3 p-5 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <p className="text-sm font-medium text-ink">Log out</p>
            <p className="text-sm text-ink-3">End your session on this device.</p>
          </div>
          <Button variant="danger-outline" onClick={handleLogout}><LogOut aria-hidden="true" /> Log out</Button>
        </Card>
      </div>
      <ConfirmDialog open={deleting} onOpenChange={setDeleting} title="Delete your account?" requireText="DELETE"
        confirmLabel="Delete account" onConfirm={handleDelete}
        description={'This is permanent. You leave every workspace you belong to, your API keys stop working, your '
          + 'calendar and mail connections are removed and your pending invites are cancelled. A workspace you own '
          + 'alone is deleted with all its jobs and candidates. If you own a workspace with other members, remove them first.'} />
    </PageContainer>
  );
};

export default Profile;
