import React, { useState } from 'react';
import { ArrowRight, CalendarPlus, Download, Eye, EyeOff, FileText, Trash2 } from 'lucide-react';
import Modal, { ConfirmDialog } from './Modal';
import { CANDIDATE_STATUSES } from '../lib/statuses';
import { DEFAULT_PREFERENCES } from '../lib/preferences';
import { Button, Select } from './common';
import CandidateDossier from './CandidateDossier';
import { ScheduleDialog } from './Scheduling';
import { usePermissions } from '../lib/permissions';
import { downloadResumeFile, exportCandidate, revealCandidateIdentity } from '../services/jobService';
import { useToast } from '../hooks/use-toast';

const CandidateModal = ({ open, candidate, job, prefs = DEFAULT_PREFERENCES, onClose, onStatusUpdate, onTakeInterview, onScheduled, onRemove, onRefresh }) => {
  const [scheduling, setScheduling] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [fetchingFile, setFetchingFile] = useState(false);
  const [revealing, setRevealing] = useState(false);
  const { can } = usePermissions();
  const { toast } = useToast();
  if (!candidate) return null;

  const download = async () => {
    setExporting(true);
    try {
      await exportCandidate(job.id, candidate.id);
    } catch (err) {
      toast({ title: 'Could not export', description: err.message, variant: 'destructive' });
    } finally {
      setExporting(false);
    }
  };

  const downloadOriginal = async () => {
    setFetchingFile(true);
    try {
      await downloadResumeFile(job.id, candidate.id, candidate.originalFile);
    } catch (err) {
      toast({ title: 'Could not download the resume', description: err.message, variant: 'destructive' });
    } finally {
      setFetchingFile(false);
    }
  };

  const reveal = async () => {
    try {
      await revealCandidateIdentity(job.id, candidate.id);
      toast({ title: 'Identity revealed' });
      onRefresh?.();
    } catch (err) {
      toast({ title: 'Could not reveal the identity', description: err.message, variant: 'destructive' });
    }
  };

  return (
    <Modal
      open={open}
      onOpenChange={(isOpen) => { if (!isOpen) onClose(); }}
      title={candidate.name}
      description={job ? `Candidate for ${job.title}` : 'Candidate dossier'}
      maxWidth="md:max-w-4xl"
      footer={(
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex items-center gap-2">
            <label htmlFor="candidate-status" className="text-sm text-ink-3">Status</label>
            <Select id="candidate-status" value={candidate.status} className="w-40" disabled={!onStatusUpdate}
              onChange={(e) => onStatusUpdate?.(candidate.id, e.target.value)}>
              {CANDIDATE_STATUSES.map((s) => <option key={s} value={s}>{s}</option>)}
            </Select>
          </div>
          <div className="flex flex-wrap items-center gap-3">
            {job && candidate.originalFile && (
              <Button variant="ghost" onClick={downloadOriginal} disabled={fetchingFile}>
                <FileText aria-hidden="true" /> {fetchingFile ? 'Downloading…' : 'Original resume'}
              </Button>
            )}
            {job && !candidate.identityHidden && can('candidate.export') && (
              <Button variant="ghost" onClick={download} disabled={exporting}>
                <Download aria-hidden="true" /> {exporting ? 'Exporting…' : 'Export data'}
              </Button>
            )}
            {onRemove && can('candidate.delete') && (
              <Button variant="danger-outline" onClick={() => onRemove(candidate)}>
                <Trash2 aria-hidden="true" /> Remove candidate
              </Button>
            )}
            {job && can('candidate.status') && (
              <Button variant="secondary" onClick={() => setScheduling(true)}>
                <CalendarPlus aria-hidden="true" /> Schedule interview
              </Button>
            )}
          {onTakeInterview && (
            <div className="flex items-center gap-3">
              {candidate.interviewScore != null && (
                <span className="text-sm text-ink-3">
                  Interview <span className="font-medium tabular-nums text-ink">{candidate.interviewScore}%</span>
                </span>
              )}
              <Button onClick={() => onTakeInterview(candidate)}>
                {candidate.interviewScore != null ? 'Open interview' : 'Start interview'} <ArrowRight aria-hidden="true" />
              </Button>
            </div>
          )}
          </div>
        </div>
      )}
    >
      {candidate.identityHidden && (
        <div className="mx-5 mt-4 flex flex-col gap-2 rounded-md border border-line bg-subtle p-3 text-sm sm:flex-row sm:items-center sm:justify-between">
          <p className="flex items-start gap-2 text-ink-2">
            <EyeOff className="mt-0.5 h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
            Blind screening on: name, contact details, links, schools and graduation years are hidden until Interview.
          </p>
          {job && can('blind.manage') && (
            <Button size="sm" variant="secondary" className="shrink-0" onClick={() => setRevealing(true)}>
              <Eye aria-hidden="true" /> Reveal identity
            </Button>
          )}
        </div>
      )}
      {job && (
        <ConfirmDialog open={revealing} onOpenChange={setRevealing} danger={false} confirmLabel="Reveal identity"
          title="Reveal this candidate's identity?"
          description="Everyone on this job will see their name and details from now on. Your name and the time are recorded."
          onConfirm={reveal} />
      )}
      {/* Radix unmounts the content while closed, so the dossier only fetches while open */}
      <CandidateDossier candidate={candidate} job={job} prefs={prefs} onRefresh={onRefresh} />
      {job && (
        <ScheduleDialog open={scheduling} onOpenChange={setScheduling} job={job} candidate={candidate}
          onDone={(r) => { if (r.candidateStatus) onStatusUpdate?.(candidate.id, r.candidateStatus); onScheduled?.(); }} />
      )}
    </Modal>
  );
};

export default CandidateModal;
