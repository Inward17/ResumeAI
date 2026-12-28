import React, { useState, useEffect, useRef, useCallback, useMemo } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import {
  Upload, Clock, Users, MapPin, FileText, AlertTriangle, Search, Briefcase, ArrowDown, ArrowUp, Loader2, ChevronRight, Trash2,
} from 'lucide-react';
import { useToast } from '../hooks/use-toast';
import usePolling from '../hooks/usePolling';
import CandidateModal from './CandidateModal';
import { ConfirmDialog } from './Modal';
import HiringTeam from './HiringTeam';
import BlindScreening, { BlindScreeningBadge, useBlindScreening } from './BlindScreening';
import { usePermissions } from '../lib/permissions';
import { ScorecardTemplateCard } from './Scorecards';
import { getScorecardCounts } from '../services/scorecardService';
import {
  getJob, getJobCandidates, getJobTasks, uploadResumes, updateCandidateStatus, deleteCandidate,
} from '../services/jobService';
import { CANDIDATE_STATUSES } from '../lib/statuses';
import { loadPreferences } from '../lib/preferences';
import { cn } from '../lib/utils';
import {
  Card, CardHeader, PageContainer, PageHeader, ScoreBar, ScoreRing, Initials, EmptyState, LoadFailed, JobStatusPill, Button,
  Segmented, SearchInput, Tag, Skeleton, StatusSelect, IconButton,
} from './common';
import { SkeletonRegion, RowsSkeleton } from './ui/skeleton';
import { SampleBanner } from './OnboardingChecklist';

const ACCEPTED_TYPES = '.pdf,.docx,.doc,.txt';

/** File names with why each couldn't be used */
const FileReasons = ({ files, limit = 10 }) => (
  <ul className="mt-1 space-y-0.5 text-ink-2">
    {files.slice(0, limit).map((f, i) => (
      <li key={i} className="break-words"><span className="font-medium text-ink">{f.name}</span>{f.reason ? `: ${f.reason}` : ''}</li>
    ))}
    {files.length > limit && <li>and {files.length - limit} more</li>}
  </ul>
);

// Failed uploads stay in the task log, so remember which ones the user already dismissed:
// { ids, older }, where older counts those past the end of the task list, which have no id here
const dismissedKey = (jobId) => `resumeai:dismissed-failures:${jobId}`;
const dismissedLettersKey = (jobId) => `resumeai:dismissed-unpaired-letters:${jobId}`;
const NONE_DISMISSED = { ids: [], older: 0 };
const readDismissed = (jobId, key = dismissedKey) => {
  try {
    const saved = JSON.parse(localStorage.getItem(key(jobId)));
    return Array.isArray(saved?.ids) ? saved : NONE_DISMISSED;
  } catch { return NONE_DISMISSED; }
};
/** What of `listed` (tasks with an id) and of the `total` in the log wasn't dismissed yet. */
const undismissed = (listed, total, dismissed) => {
  const ids = new Set(listed.map((t) => t.id));
  // Not in the list any more, but dismissed when they were
  const unlisted = Math.max(0, total - listed.length - dismissed.ids.filter((id) => !ids.has(id)).length);
  const items = listed.filter((t) => !dismissed.ids.includes(t.id));
  return {
    items, count: items.length + Math.max(0, unlisted - dismissed.older),
    all: { ids: [...new Set([...dismissed.ids, ...ids])], older: unlisted },
  };
};

const SORTS = {
  match: (a, b) => (b.jdMatchScore ?? -1) - (a.jdMatchScore ?? -1),
  credibility: (a, b) => (b.verificationScore ?? -1) - (a.verificationScore ?? -1),
  name: (a, b) => a.name.localeCompare(b.name),
};

const SortHeader = ({ id, label, sort, setSort, className }) => {
  const active = sort === id;
  const Arrow = id === 'name' ? ArrowUp : ArrowDown;
  return (
    <th scope="col" aria-sort={active ? (id === 'name' ? 'ascending' : 'descending') : 'none'} className={cn('px-3 py-2.5 font-medium', className)}>
      <button type="button" onClick={() => setSort(id)}
        className={cn('inline-flex items-center gap-1 rounded uppercase tracking-[0.08em] transition-colors hover:text-ink', active && 'text-ink')}>
        {label}
        <Arrow className={cn('h-3.5 w-3.5', active ? 'opacity-100' : 'opacity-0')} aria-hidden="true" />
      </button>
    </th>
  );
};

const CredibilityCell = ({ candidate, prefs }) => {
  const low = candidate.verificationScore != null && candidate.verificationScore < prefs.verificationThreshold;
  return (
    <div className="flex items-center gap-1.5">
      {candidate.verificationState === 'not_checked'
        ? <span className="flex-1 text-xs text-ink-3">Not checked yet</span>
        : <ScoreBar value={candidate.verificationScore} strong={prefs.verificationThreshold} label="Credibility" className="flex-1" />}
      {low && (
        <span title={`Below your ${prefs.verificationThreshold}% review threshold`}>
          <AlertTriangle className="h-4 w-4 shrink-0 text-warning" aria-label="Needs manual review" />
        </span>
      )}
    </div>
  );
};

const CandidatePipeline = () => {
  const { jobId } = useParams();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { toast } = useToast();
  const prefs = useMemo(loadPreferences, []);
  const { can } = usePermissions();
  const canMove = can('candidate.status');
  const canDelete = can('candidate.delete');
  const [removing, setRemoving] = useState(null); // candidate waiting for the remove confirmation

  const [job, setJob] = useState(null);
  // The sample job takes no uploads (the API refuses them too)
  const canUpload = can('candidate.upload') && !job?.isSample && job?.status !== 'Closed';
  const [jobError, setJobError] = useState(null);
  const [candidates, setCandidates] = useState([]);
  const [scorecardCounts, setScorecardCounts] = useState({}); // { [candidateId]: { submitted, total } }
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(null); // {processed, total} files sent
  const [taskCounts, setTaskCounts] = useState(null); // backend processing status
  const [batch, setBatch] = useState(null); // {base, total} — progress of the latest upload
  const [pollKey, setPollKey] = useState(0);
  const [dragOver, setDragOver] = useState(false);
  const [query, setQuery] = useState('');
  // Reports link here with ?status=Shortlisted to open the pipeline on that stage
  const [statusFilter, setStatusFilter] = useState(() => (CANDIDATE_STATUSES.includes(searchParams.get('status')) ? searchParams.get('status') : 'All'));
  const [sort, setSort] = useState('match');
  const [showFullDescription, setShowFullDescription] = useState(false);
  const [failedFiles, setFailedFiles] = useState([]); // newest first: { id, name (null in blind jobs), error }
  const [skippedFiles, setSkippedFiles] = useState([]); // { filename, reason } left out of the last upload
  const [dismissedFailures, setDismissedFailures] = useState(() => readDismissed(jobId));
  // Cover letters in an upload that matched no resume: { count, files }
  const [unpairedLetters, setUnpairedLetters] = useState({ count: 0, files: [] });
  const [dismissedLetters, setDismissedLetters] = useState(() => readDismissed(jobId, dismissedLettersKey));
  const [listFailed, setListFailed] = useState(false);
  const lastFinished = useRef(null);
  const fileInputRef = useRef(null);
  const dragDepth = useRef(0);

  const selectedId = searchParams.get('candidate');
  const selectedCandidate = candidates.find((c) => c.id === selectedId) || null;
  const blind = useBlindScreening(job);

  const loadJob = useCallback(() => {
    setJobError(null);
    getJob(jobId).then(setJob).catch(setJobError);
  }, [jobId]);

  useEffect(() => {
    setDismissedFailures(readDismissed(jobId));
    setDismissedLetters(readDismissed(jobId, dismissedLettersKey));
    setJob(null);
    loadJob();
  }, [jobId, loadJob]);

  useEffect(() => { if (job?.title) document.title = `${job.title} — HireCert`; }, [job?.title]);

  const fetchCandidates = useCallback(async (silent = false) => {
    try {
      if (!silent) setLoading(true);
      setCandidates(await getJobCandidates(jobId));
      setListFailed(false);
      // Only an indicator: the list still works if this fails
      getScorecardCounts(jobId).then(setScorecardCounts).catch(() => {});
    } catch {
      // A failed refresh keeps the list that is already shown
      if (!silent) setListFailed(true);
    } finally {
      if (!silent) setLoading(false);
    }
  }, [jobId]);

  useEffect(() => { fetchCandidates(); }, [fetchCandidates]);

  // Poll resume processing status while anything is queued/processing and
  // refresh the list as candidates finish (they appear once verified).
  // A new upload (pollKey) starts polling again.
  const pollTasks = useCallback(async (signal) => {
    const { counts, unpaired_cover_letters: unpaired = 0, tasks = [] } = await getJobTasks(jobId, { signal });
    setTaskCounts(counts);
    setFailedFiles(tasks.filter((t) => t.status === 'failed').map((t) => ({ id: t.task_id, name: t.original_filename, error: t.error })));
    setUnpairedLetters({
      count: unpaired,
      files: tasks.filter((t) => t.status === 'cover_letter_unpaired').map((t) => ({ id: t.task_id, name: t.original_filename })),
    });
    const finished = counts.done + counts.failed;
    if (lastFinished.current !== null && finished !== lastFinished.current) fetchCandidates(true);
    lastFinished.current = finished;
    const active = counts.queued + counts.processing;
    return active > 0 ? `${counts.queued}/${counts.processing}/${finished}/${unpaired}` : null;
  }, [jobId, pollKey, fetchCandidates]);
  usePolling(pollTasks);

  const uploadFiles = async (fileList) => {
    const files = Array.from(fileList || []);
    if (files.length === 0 || uploading) return;
    setUploading(true);
    setUploadProgress({ processed: 0, total: files.length });
    setBatch({ base: taskCounts ? taskCounts.done + taskCounts.failed : 0, total: files.length });
    try {
      const { saved, skipped } = await uploadResumes(jobId, files, (processed, total) => setUploadProgress({ processed, total }));
      setSkippedFiles(skipped);
      if (skipped.length) setBatch((b) => b && { ...b, total: Math.max(1, saved.length) });
      if (saved.length) toast({ title: `${saved.length} resume${saved.length === 1 ? '' : 's'} uploaded`, description: 'Screening runs in the background — candidates appear as each one finishes.' });
    } catch (err) {
      toast({ title: 'Upload failed', description: err.message, variant: 'destructive' });
    } finally {
      setUploading(false);
      setUploadProgress(null);
      if (fileInputRef.current) fileInputRef.current.value = '';
      setPollKey((k) => k + 1);
    }
  };

  const handleStatusUpdate = async (candidateId, status) => {
    const candidate = candidates.find((c) => c.id === candidateId);
    const previous = candidate?.status;
    setCandidates((prev) => prev.map((c) => (c.id === candidateId ? { ...c, status } : c)));
    try {
      const r = await updateCandidateStatus(jobId, candidateId, status);
      toast({ title: `Moved to ${status}`, description: r.interview_still_booked ? 'Their interview is still booked. Cancel it on the Interviews page.' : undefined });
      // Blind screening shows the identity from Interview on and hides it again further back:
      // reload to get the row as it may be shown now
      if (candidate?.identityHidden || candidate?.identityRevealed) fetchCandidates(true);
    } catch (err) {
      setCandidates((prev) => prev.map((c) => (c.id === candidateId ? { ...c, status: previous } : c)));
      toast({ title: 'Could not update status', description: err.message, variant: 'destructive' });
    }
  };

  const removeCandidate = async (c) => {
    try {
      const {
        candidate_purged: purged, files_pending_cleanup: filesLeft = 0, calendar_events_left: eventsLeft = 0,
      } = await deleteCandidate(jobId, c.id);
      setCandidates((prev) => prev.filter((x) => x.id !== c.id));
      if (selectedId === c.id) setSearchParams({}, { replace: true });
      const notes = [];
      if (filesLeft) notes.push(`${filesLeft} resume file${filesLeft === 1 ? '' : 's'} couldn't be deleted yet; deletion is retried automatically.`);
      if (eventsLeft) notes.push("A cancelled interview is still on the organizer's calendar; delete it there.");
      toast({ title: `${c.name} removed`, description: notes.join(' ') || (purged ? 'Their resume data and verification results were deleted.'
        : 'They are still in another job, so their resume data stays there.') });
    } catch (err) {
      toast({ title: 'Could not remove candidate', description: err.message, variant: 'destructive' });
    }
  };

  const openCandidate = (c) => setSearchParams({ candidate: c.id });
  const closeCandidate = () => setSearchParams({}, { replace: true });

  // Page-wide drag and drop (dragenter/leave fire for every child, so count depth)
  const dragProps = {
    onDragEnter: (e) => { if (e.dataTransfer.types.includes('Files')) { dragDepth.current += 1; setDragOver(true); } },
    onDragOver: (e) => e.preventDefault(),
    onDragLeave: () => { dragDepth.current = Math.max(0, dragDepth.current - 1); if (!dragDepth.current) setDragOver(false); },
    onDrop: (e) => { e.preventDefault(); dragDepth.current = 0; setDragOver(false); uploadFiles(e.dataTransfer.files); },
  };

  const activeTasks = taskCounts ? taskCounts.queued + taskCounts.processing : 0;
  const failures = undismissed(failedFiles, taskCounts?.failed || 0, dismissedFailures);
  const newFailures = failures.count;
  const unpaired = undismissed(unpairedLetters.files, unpairedLetters.count, dismissedLetters);
  const newUnpaired = unpaired.count;
  const unpairedNames = unpaired.items.map((f) => f.name).filter(Boolean);
  const dismiss = (key, set, all) => {
    set(all);
    try { localStorage.setItem(key(jobId), JSON.stringify(all)); } catch { /* storage blocked: hides until reload */ }
  };
  const dismissUnpaired = () => dismiss(dismissedLettersKey, setDismissedLetters, unpaired.all);
  const dismissFailures = () => dismiss(dismissedKey, setDismissedFailures, failures.all);
  const processingPct = (() => {
    if (!taskCounts || activeTasks === 0) return 100;
    if (batch) {
      const finished = taskCounts.done + taskCounts.failed - batch.base;
      return Math.max(0, Math.min(100, Math.round((finished / batch.total) * 100)));
    }
    return Math.round(((taskCounts.done + taskCounts.failed) / (taskCounts.total || 1)) * 100);
  })();

  const q = query.trim().toLowerCase();
  const visible = [...candidates].sort(SORTS[sort]).filter((c) => (statusFilter === 'All' || c.status === statusFilter)
    && (!q || c.name.toLowerCase().includes(q) || (c.email || '').toLowerCase().includes(q)));
  const rankOf = new Map([...candidates].sort(SORTS.match).map((c, i) => [c.id, i + 1]));
  const avg = (key) => {
    const vals = candidates.map((c) => c[key]).filter((v) => v != null);
    return vals.length ? Math.round(vals.reduce((s, v) => s + v, 0) / vals.length) : null;
  };
  const scored = candidates.map((c) => c.jdMatchScore).filter((v) => v != null);
  const topMatch = scored.length ? Math.max(...scored) : null;
  const strongMatches = scored.filter((v) => v >= prefs.matchThreshold).length;
  const needsReview = candidates.filter((c) => c.verificationScore != null && c.verificationScore < prefs.verificationThreshold).length;
  const statusItems = [
    { id: 'All', label: 'All', count: candidates.length },
    ...CANDIDATE_STATUSES.map((s) => ({ id: s, label: s, count: candidates.filter((c) => c.status === s).length }))
      .filter((s) => s.count > 0 || s.id === statusFilter),
  ];

  if (jobError) {
    return (
      <PageContainer>
        <Card>
          {jobError.notFound ? (
            <EmptyState heading="h1" icon={Briefcase} title="Job not found" description="It may have been deleted, or it belongs to another account."
              action={<Button onClick={() => navigate('/jobs')}>Back to jobs</Button>} />
          ) : <LoadFailed heading="h1" what="this job" onRetry={() => { loadJob(); fetchCandidates(); }} />}
        </Card>
      </PageContainer>
    );
  }

  const chooseFiles = () => fileInputRef.current?.click();
  const showBigDropzone = canUpload && !loading && !listFailed && candidates.length === 0 && activeTasks === 0 && !uploading;

  return (
    <div className="relative min-h-full" {...(canUpload ? dragProps : {})}>
      <input ref={fileInputRef} type="file" multiple accept={ACCEPTED_TYPES} className="sr-only" tabIndex={-1}
        aria-hidden="true" onChange={(e) => uploadFiles(e.target.files)} />

      {dragOver && (
        <div className="pointer-events-none absolute inset-3 z-30 flex items-center justify-center rounded-lg border-2 border-dashed border-primary bg-primary-soft/85 backdrop-blur-sm">
          <p className="flex items-center gap-2 text-base font-semibold text-primary-soft-fg"><Upload className="h-5 w-5" aria-hidden="true" />Drop resumes to upload</p>
        </div>
      )}

      <PageContainer>
        <PageHeader
          back={{ to: '/jobs', label: 'Jobs' }}
          title={job ? (
            <span className="flex flex-wrap items-center gap-x-3 gap-y-1">{job.title}<JobStatusPill status={job.status} /></span>
          ) : <SkeletonRegion label="Loading job"><Skeleton className="h-8 w-64" /></SkeletonRegion>}
          meta={job && (
            <>
              {job.department && <span className="flex items-center gap-1.5"><Briefcase className="h-3.5 w-3.5" aria-hidden="true" />{job.department}</span>}
              {job.location && <span className="flex items-center gap-1.5"><MapPin className="h-3.5 w-3.5" aria-hidden="true" />{job.location}</span>}
              {job.employmentType && <span className="flex items-center gap-1.5"><Clock className="h-3.5 w-3.5" aria-hidden="true" />{job.employmentType}</span>}
              <span className="flex items-center gap-1.5"><Users className="h-3.5 w-3.5" aria-hidden="true" />{candidates.length} candidate{candidates.length === 1 ? '' : 's'}</span>
              {blind.on && <BlindScreeningBadge />}
            </>
          )}
          action={canUpload && !showBigDropzone && (
            <Button onClick={chooseFiles} disabled={uploading}>
              {uploading ? <Loader2 className="animate-spin" aria-hidden="true" /> : <Upload aria-hidden="true" />}
              {uploading ? 'Uploading…' : 'Upload resumes'}
            </Button>
          )}
        />

        {job?.isSample && <SampleBanner />}

        {canUpload && (
          <p className="mb-4 text-xs text-ink-3">
            Tell candidates how their data is used. <Link to="/privacy#candidates" className="underline hover:text-ink">Copy the candidate notice</Link>
          </p>
        )}

        {/* Upload / screening progress */}
        {(uploading || activeTasks > 0 || newFailures > 0 || newUnpaired > 0 || skippedFiles.length > 0) && (
          <Card className="mb-5 p-4" aria-live="polite">
            {(uploading && uploadProgress) || activeTasks > 0 ? (
              <>
                <div className="mb-2 flex items-center justify-between gap-3 text-sm">
                  <span className="flex items-center gap-2 font-medium text-ink">
                    <Loader2 className="h-4 w-4 animate-spin text-primary-text" aria-hidden="true" />
                    {uploading
                      ? `Uploading ${uploadProgress.processed} of ${uploadProgress.total}…`
                      : `Screening resumes — ${taskCounts.processing} in progress, ${taskCounts.queued} queued`}
                  </span>
                  <span className="tabular-nums text-ink-3">
                    {uploading ? Math.round((uploadProgress.processed / uploadProgress.total) * 100) : processingPct}%
                  </span>
                </div>
                <div className="h-1.5 overflow-hidden rounded-full bg-subtle">
                  <div className="h-full rounded-full bg-primary transition-all duration-500"
                    style={{ width: `${uploading ? (uploadProgress.processed / uploadProgress.total) * 100 : processingPct}%` }} />
                </div>
                {!uploading && <p className="mt-2 text-xs text-ink-3">You can leave this page — screening continues in the background.</p>}
              </>
            ) : null}
            {newFailures > 0 && !uploading && (
              <div className={cn('flex items-start gap-2 text-sm text-danger', activeTasks > 0 && 'mt-3 border-t border-line pt-3')}>
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                <div className="min-w-0 flex-1">
                  <p>{newFailures} resume{newFailures === 1 ? '' : 's'} could not be processed.</p>
                  <FileReasons files={failures.items.map((f) => ({ name: f.name || 'A resume (name hidden)', reason: f.error }))} />
                </div>
                <Button variant="ghost" size="sm" onClick={dismissFailures}>Dismiss</Button>
              </div>
            )}
            {skippedFiles.length > 0 && !uploading && (
              <div className={cn('flex items-start gap-2 text-sm text-danger', (activeTasks > 0 || newFailures > 0) && 'mt-3 border-t border-line pt-3')}>
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                <div className="min-w-0 flex-1">
                  <p>{skippedFiles.length} file{skippedFiles.length === 1 ? ' was' : 's were'} not uploaded.</p>
                  <FileReasons files={skippedFiles.map((f) => ({ name: f.filename, reason: f.reason }))} />
                </div>
                <Button variant="ghost" size="sm" onClick={() => setSkippedFiles([])}>Dismiss</Button>
              </div>
            )}
            {newUnpaired > 0 && !uploading && (
              <div className={cn('flex items-start gap-2 text-sm text-warning', (activeTasks > 0 || newFailures > 0 || skippedFiles.length > 0) && 'mt-3 border-t border-line pt-3')}>
                <FileText className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                <p className="flex-1">
                  {newUnpaired} cover letter{newUnpaired === 1 ? '' : 's'} had no matching resume
                  {unpairedNames.length > 0 && `: ${unpairedNames.join(', ')}`}.
                  {' '}Open the candidate and attach it under Cover letter.
                </p>
                <Button variant="ghost" size="sm" onClick={dismissUnpaired}>Dismiss</Button>
              </div>
            )}
          </Card>
        )}

        {showBigDropzone ? (
          <>
          <Card className="border-dashed border-line-strong">
            <div className="flex flex-col items-center px-6 py-14 text-center">
              <div className="mb-4 flex h-12 w-12 items-center justify-center rounded-full border border-line bg-canvas">
                <Upload className="h-5 w-5 text-ink-2" aria-hidden="true" />
              </div>
              <p className="font-serif text-3xl text-ink">Upload resumes to start screening</p>
              <p className="mt-1 max-w-md text-sm text-ink-3">
                Drag and drop PDF, DOCX or TXT files anywhere on this page. Each resume is parsed, verified and ranked against this job. Cover letters in the same upload are matched to their resumes.
              </p>
              <Button onClick={chooseFiles} className="mt-5"><Upload aria-hidden="true" /> Choose files</Button>
            </div>
          </Card>
          {job && <div className="mt-6 max-w-sm"><HiringTeam job={job} onChange={setJob} /></div>}
          <div className="mt-6 max-w-md"><ScorecardTemplateCard jobId={jobId} /></div>
          </>
        ) : (
          <div className="grid grid-cols-1 items-start gap-6 xl:grid-cols-[minmax(0,1fr)_300px]">
            {/* Candidates */}
            <Card className="overflow-hidden">
              <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line p-3">
                <Segmented label="Filter by status" items={statusItems} value={statusFilter} onChange={setStatusFilter} />
                <SearchInput value={query} onChange={setQuery} placeholder="Search name or email" className="w-full sm:w-56" />
              </div>

              {loading ? (
                <SkeletonRegion label="Loading candidates"><RowsSkeleton rows={5} avatar /></SkeletonRegion>
              ) : listFailed ? (
                <LoadFailed what="the candidates" onRetry={() => fetchCandidates()} />
              ) : candidates.length === 0 ? (
                <EmptyState icon={FileText} title="No candidates yet"
                  description={canUpload ? 'Resumes are being screened — candidates appear here as each one finishes.'
                    : 'No resumes have been added to this job yet.'} />
              ) : visible.length === 0 ? (
                <EmptyState icon={Search} title="No matching candidates" description="Try a different search or status."
                  action={<Button variant="secondary" onClick={() => { setQuery(''); setStatusFilter('All'); }}>Clear filters</Button>} />
              ) : (
                <>
                  {/* Desktop table */}
                  <div className="relative hidden animate-fade-in overflow-x-auto md:block" role="region" aria-label="Candidates" tabIndex={0}>
                  {/* Fixed columns: a long name is cut, never the score or status columns */}
                  <table className="w-full min-w-[760px] table-fixed text-sm">
                    <thead className="border-b border-line text-left text-xs uppercase tracking-[0.08em] text-ink-3">
                      <tr>
                        <th scope="col" className="w-12 py-2.5 pl-5 pr-1 font-medium">#</th>
                        <SortHeader id="name" label="Candidate" sort={sort} setSort={setSort} />
                        <SortHeader id="match" label="Role match" sort={sort} setSort={setSort} className="w-[19%]" />
                        <SortHeader id="credibility" label="Credibility" sort={sort} setSort={setSort} className="w-[19%]" />
                        <th scope="col" className="w-40 px-3 py-2.5 font-medium">Status</th>
                        <th scope="col" className="w-20"><span className="sr-only">Open</span></th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-line">
                      {visible.map((c) => (
                        <tr key={c.id} onClick={() => openCandidate(c)} className="group cursor-pointer transition-colors hover:bg-subtle/70">
                          <td className="py-3 pl-5 pr-1 text-xs tabular-nums text-ink-3">{rankOf.get(c.id)}</td>
                          <td className="px-3 py-3">
                            <div className="flex min-w-0 items-center gap-3">
                              <Initials name={c.name} className="h-8 w-8" />
                              <div className="min-w-0">
                                <button type="button" title={c.name} onClick={(e) => { e.stopPropagation(); openCandidate(c); }}
                                  className="block max-w-full truncate rounded text-left font-medium text-ink hover:text-primary-text">
                                  {c.name}
                                </button>
                                <p className="truncate text-xs text-ink-3">
                                  {c.identityHidden ? 'Identity hidden' : (c.email || 'No email on resume')}{c.hasCoverLetter && ' · Cover letter'}
                                  {scorecardCounts[c.id] && ` · Scorecards ${scorecardCounts[c.id].submitted}/${scorecardCounts[c.id].total}`}
                                </p>
                              </div>
                            </div>
                          </td>
                          <td className="px-3 py-3"><ScoreBar value={c.jdMatchScore} strong={prefs.matchThreshold} label="Role match" /></td>
                          <td className="px-3 py-3"><CredibilityCell candidate={c} prefs={prefs} /></td>
                          <td className="px-3 py-3"><StatusSelect candidate={c} onChange={handleStatusUpdate} disabled={!canMove} /></td>
                          <td className="pr-4">
                            <div className="flex items-center justify-end gap-1">
                              {canDelete && (
                                <IconButton label={`Remove ${c.name}`} onClick={(e) => { e.stopPropagation(); setRemoving(c); }}
                                  className="opacity-0 hover:text-danger focus-visible:opacity-100 group-hover:opacity-100">
                                  <Trash2 aria-hidden="true" />
                                </IconButton>
                              )}
                              <ChevronRight className="h-4 w-4 text-ink-3 opacity-0 transition-opacity group-hover:opacity-100" aria-hidden="true" />
                            </div>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  </div>

                  {/* Phone list */}
                  <ul className="animate-fade-in divide-y divide-line md:hidden">
                    {visible.map((c) => (
                      <li key={c.id} className="space-y-3 p-4">
                          <button type="button" onClick={() => openCandidate(c)} className="flex w-full min-w-0 items-center gap-3 text-left">
                            <Initials name={c.name} />
                            <div className="min-w-0">
                              <p className="line-clamp-2 text-sm font-medium text-ink [overflow-wrap:anywhere]">{c.name}</p>
                              <p className="truncate text-xs text-ink-3">
                                {c.identityHidden ? 'Identity hidden' : (c.email || 'No email on resume')}{c.hasCoverLetter && ' · Cover letter'}
                                {scorecardCounts[c.id] && ` · Scorecards ${scorecardCounts[c.id].submitted}/${scorecardCounts[c.id].total}`}
                              </p>
                            </div>
                          </button>
                        <div className="flex items-center justify-between gap-3">
                          <StatusSelect candidate={c} onChange={handleStatusUpdate} disabled={!canMove} />
                          {canDelete && (
                            <IconButton label={`Remove ${c.name}`} onClick={() => setRemoving(c)} className="shrink-0 hover:text-danger">
                              <Trash2 aria-hidden="true" />
                            </IconButton>
                          )}
                        </div>
                        <div className="grid grid-cols-2 gap-4 text-xs text-ink-3">
                          <div><p className="mb-1">Role match</p><ScoreBar value={c.jdMatchScore} strong={prefs.matchThreshold} label="Role match" /></div>
                          <div><p className="mb-1">Credibility</p><CredibilityCell candidate={c} prefs={prefs} /></div>
                        </div>
                      </li>
                    ))}
                  </ul>
                </>
              )}
            </Card>

            {/* Summary */}
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:sticky xl:top-6 xl:grid-cols-1">
              {candidates.length > 0 && (
                <Card>
                  <CardHeader title="Score overview" />
                  <div className="grid grid-cols-3 gap-2 p-4">
                    <ScoreRing value={topMatch} label="Top match" strong={prefs.matchThreshold} />
                    <ScoreRing value={avg('jdMatchScore')} label="Avg match" strong={prefs.matchThreshold} />
                    <ScoreRing value={avg('verificationScore')} label="Avg credibility" strong={prefs.verificationThreshold} />
                  </div>
                  <dl className="divide-y divide-line border-t border-line text-sm">
                    <div className="flex justify-between px-4 py-2.5">
                      <dt className="text-ink-3">Strong matches (≥{prefs.matchThreshold}%)</dt>
                      <dd className="font-medium tabular-nums text-ink">{strongMatches}</dd>
                    </div>
                    <div className="flex justify-between px-4 py-2.5">
                      <dt className="text-ink-3">Need manual review</dt>
                      <dd className={cn('font-medium tabular-nums', needsReview ? 'text-warning' : 'text-ink')}>{needsReview}</dd>
                    </div>
                  </dl>
                </Card>
              )}

              {job && <HiringTeam job={job} onChange={setJob} />}
              {job && <BlindScreening job={job} onChange={(j) => { setJob(j); fetchCandidates(true); }} />}

              <Card>
                <CardHeader title="About this role" />
                <div className="p-4">
                  {job ? (
                    <>
                      <p className={cn('whitespace-pre-line text-sm leading-relaxed text-ink-2', !showFullDescription && 'line-clamp-5')}>
                        {job.description || 'No description provided.'}
                      </p>
                      {job.description?.length > 280 && (
                        <button type="button" onClick={() => setShowFullDescription((v) => !v)}
                          className="mt-1.5 text-sm font-medium text-primary-text hover:underline">
                          {showFullDescription ? 'Show less' : 'Show more'}
                        </button>
                      )}
                      {job.requirements?.length > 0 && (
                        <div className="mt-4">
                          <p className="mb-2 text-xs font-medium text-ink-3">Required skills</p>
                          <div className="flex flex-wrap gap-1.5">{job.requirements.map((skill) => <Tag key={skill}>{skill}</Tag>)}</div>
                        </div>
                      )}
                    </>
                  ) : <SkeletonRegion label="Loading job details" className="space-y-2"><Skeleton className="h-4" /><Skeleton className="h-4 w-4/5" /><Skeleton className="h-4 w-3/5" /></SkeletonRegion>}
                </div>
              </Card>

              <ScorecardTemplateCard jobId={jobId} />
            </div>
          </div>
        )}
      </PageContainer>

      <CandidateModal
        open={!!selectedCandidate}
        candidate={selectedCandidate}
        job={job}
        prefs={prefs}
        onClose={closeCandidate}
        onStatusUpdate={canMove ? handleStatusUpdate : undefined}
        onTakeInterview={(c) => navigate(`/jobs/${jobId}/candidates/${c.id}/interview`)}
        onRemove={canDelete ? setRemoving : undefined}
        onRefresh={() => fetchCandidates(true)}
      />
      <ConfirmDialog open={!!removing} onOpenChange={(o) => !o && setRemoving(null)}
        title={`Remove ${removing?.name || 'this candidate'} from this job?`}
        description={'This is permanent and can\'t be undone. Their application, status history, evaluations, scorecards, '
          + 'cover letter, interview questions and past or proposed interviews for this job are deleted. If they are in no '
          + 'other job, their resume data and verification results are deleted too.'}
        confirmLabel="Remove candidate" onConfirm={() => removeCandidate(removing)} />
    </div>
  );
};

export default CandidatePipeline;
