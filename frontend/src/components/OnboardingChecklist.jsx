/**
 * First-run checklist on the dashboard and the "Try a sample pipeline" button.
 * Steps are ticked by the backend from the workspace's real data; dismissing is saved
 * per person and workspace on the server (app/routes/onboarding_routes.py).
 */
import React, { useEffect, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { CheckCircle2, Circle, FlaskConical, Loader2, X } from 'lucide-react';
import { createSampleJob, dismissOnboarding, getOnboarding, removeSampleJob } from '../services/orgService';
import { ConfirmDialog } from './Modal';
import { useToast } from '../hooks/use-toast';
import { Button, Card, IconButton } from './common';
import { usePermissions } from '../lib/permissions';

/** Opens the sample job, creating it first if the workspace has none. */
export const useTrySample = () => {
  const [busy, setBusy] = useState(false);
  const navigate = useNavigate();
  const { toast } = useToast();
  const trySample = async () => {
    setBusy(true);
    try {
      const { job_id: id } = await createSampleJob();
      navigate(`/jobs/${id}`);
    } catch (err) {
      toast({ title: 'Could not add the sample pipeline', description: err.message, variant: 'destructive' });
      setBusy(false);
    }
  };
  return { trySample, busy };
};

export const TrySampleButton = ({ variant = 'secondary' }) => {
  const { trySample, busy } = useTrySample();
  return (
    <Button variant={variant} onClick={trySample} disabled={busy}>
      {busy ? <Loader2 className="animate-spin" aria-hidden="true" /> : <FlaskConical aria-hidden="true" />}
      Try a sample pipeline
    </Button>
  );
};

/** Shown on the sample job's pipeline: says the data is fictional and removes it. */
export const SampleBanner = () => {
  const [confirming, setConfirming] = useState(false);
  const navigate = useNavigate();
  const { toast } = useToast();
  const { can } = usePermissions();
  const remove = async () => {
    try {
      await removeSampleJob();
      toast({ title: 'Sample data removed' });
      navigate('/dashboard');
    } catch (err) {
      toast({ title: 'Could not remove the sample data', description: err.message, variant: 'destructive' });
    }
  };
  return (
    <Card className="mb-5 flex flex-wrap items-center gap-3 border-primary/40 bg-primary-soft px-4 py-3">
      <FlaskConical className="h-5 w-5 shrink-0 text-primary-soft-fg" aria-hidden="true" />
      <p className="min-w-0 flex-1 text-sm text-primary-soft-fg">
        <span className="font-semibold">Sample job.</span> These candidates are fictional and already screened, so nothing here
        uses AI credits, and it takes no uploads, verification or AI requests. It is left out of reports.
      </p>
      {can('job.delete') && <Button variant="secondary" onClick={() => setConfirming(true)}>Remove sample data</Button>}
      <ConfirmDialog open={confirming} onOpenChange={setConfirming} title="Remove the sample data?"
        description="The sample job, its fictional candidates and any resumes uploaded to it are deleted. Your other jobs and their candidates are not touched."
        confirmLabel="Remove sample data" onConfirm={remove} />
    </Card>
  );
};

const STEPS = {
  create_job: { title: 'Create your first job', body: 'Paste the description and the skills that matter.' },
  add_candidates: { title: 'Upload resumes, or try the sample', body: 'Resumes are parsed, verified and ranked for you.' },
  review_shortlist: { title: 'Shortlist a candidate', body: 'Open a job and move someone to Shortlisted.' },
  open_interview_kit: { title: 'Open an interview kit', body: 'Tailored questions for a shortlisted candidate.' },
  invite_teammate: { title: 'Invite a teammate', body: 'Hiring managers and interviewers see only their jobs.' },
};

const OnboardingChecklist = () => {
  const [state, setState] = useState(null);
  const { can, restricted, role } = usePermissions();
  const { toast } = useToast();

  useEffect(() => {
    let live = true;
    getOnboarding().then((s) => live && setState(s)).catch(() => {}); // optional help: no error toast
    return () => { live = false; };
  }, []);

  if (!state || state.dismissed || state.complete || restricted || !can('job.create')) return null;

  const sampleJob = state.sample_job_id && `/jobs/${state.sample_job_id}`;
  const link = {
    create_job: '/jobs?new=1',
    review_shortlist: sampleJob || '/jobs',
    open_interview_kit: sampleJob || '/jobs',
    // Only owners and admins can invite
    invite_teammate: ['owner', 'admin'].includes(role) ? '/settings?tab=team' : null,
  };
  const done = state.steps.filter((s) => s.done).length;

  const dismiss = async () => {
    try {
      await dismissOnboarding();
      setState((s) => ({ ...s, dismissed: true }));
    } catch (err) {
      toast({ title: 'Could not hide the checklist', description: err.message, variant: 'destructive' });
    }
  };

  return (
    <Card className="mb-6 overflow-hidden" role="region" aria-labelledby="onboarding-title">
      <div className="flex items-start justify-between gap-3 border-b border-line px-5 py-4">
        <div>
          <h2 id="onboarding-title" className="text-sm font-semibold text-ink">Get started</h2>
          <p className="mt-0.5 text-xs text-ink-3">{done} of {state.steps.length} done</p>
          <div className="mt-2 h-1.5 w-40 overflow-hidden rounded-full bg-subtle" aria-hidden="true">
            <div className="h-full rounded-full bg-primary" style={{ width: `${(done / state.steps.length) * 100}%` }} />
          </div>
        </div>
        <IconButton label="Hide the getting started checklist" onClick={dismiss}><X aria-hidden="true" /></IconButton>
      </div>
      <ol className="divide-y divide-line">
        {state.steps.map(({ id, done: isDone }) => {
          const { title, body } = STEPS[id] || { title: id, body: '' };
          return (
            <li key={id} className="flex flex-wrap items-center gap-x-3 gap-y-2 px-5 py-3">
              {isDone
                ? <CheckCircle2 className="h-5 w-5 shrink-0 text-primary" aria-hidden="true" />
                : <Circle className="h-5 w-5 shrink-0 text-ink-3" aria-hidden="true" />}
              <div className="min-w-0 flex-1">
                <p className={isDone ? 'text-sm text-ink-3 line-through' : 'text-sm font-medium text-ink'}>
                  {title}<span className="sr-only">{isDone ? ' (done)' : ' (not done yet)'}</span>
                </p>
                {!isDone && <p className="text-xs text-ink-3">{body}</p>}
              </div>
              {!isDone && (id === 'add_candidates' ? (
                <div className="flex flex-wrap gap-2">
                  <Link to="/jobs" className="text-sm font-medium text-primary-text hover:underline">Upload resumes</Link>
                  {!state.sample_job_id && <TrySampleButton />}
                </div>
              ) : link[id] ? (
                <Link to={link[id]} className="text-sm font-medium text-primary-text hover:underline">
                  {id === 'create_job' ? 'Create job' : id === 'invite_teammate' ? 'Invite' : 'Open'}
                  <span className="sr-only">: {title}</span>
                </Link>
              ) : id === 'invite_teammate' && <span className="text-xs text-ink-3">Ask an owner or admin</span>)}
            </li>
          );
        })}
      </ol>
    </Card>
  );
};

export default OnboardingChecklist;
