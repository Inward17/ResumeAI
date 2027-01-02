/**
 * Job Service - API calls for job management
 * 
 * The backend uses snake_case field names (job_title, is_active, etc.)
 * The frontend uses camelCase (title, status, etc.)
 * Transform functions bridge the gap at the service boundary.
 */

import { apiFetch, errorDetail } from './api';
import { normalizeStatus } from '../lib/statuses';

/* ─────────────────────────────────────────────────────────────
 *  Transform: Backend (snake_case) ➜ Frontend (camelCase)
 * ───────────────────────────────────────────────────────────── */
const transformJobFromAPI = (job) => ({
    id: job.id,
    title: job.job_title,
    description: job.job_description,
    requirements: job.required_skills || [],
    preferredSkills: job.preferred_skills || [],
    experienceLevel: job.experience_level,
    employmentType: job.employment_type,
    location: job.location,
    department: job.department || '',
    salaryMin: job.salary_min ?? null,
    salaryMax: job.salary_max ?? null,
    // Older backends only send is_active
    status: job.status || (job.is_active ? 'Active' : 'Closed'),
    totalCandidates: job.total_candidates || 0,
    screened: job.screened || 0,
    shortlisted: job.shortlisted || 0,
    postedAt: job.posted_at,
    teamUids: job.team_uids || [],
    // Blind screening override: true/false, or null to follow the workspace setting
    blindScreening: job.blind_screening ?? null,
    isSample: !!job.is_sample,
    // Sent back when saving, so an edit can't overwrite one made after this was loaded
    version: job.version ?? null,
});

/* ─────────────────────────────────────────────────────────────
 *  Transform: Frontend (camelCase) ➜ Backend (snake_case)
 * ───────────────────────────────────────────────────────────── */
const toNumberOrNull = (v) => (v === '' || v === null || v === undefined || Number.isNaN(Number(v)) ? null : Number(v));

const transformJobToAPI = (job) => ({
    job_title: job.title,
    job_description: job.description,
    required_skills: job.requirements || [],
    preferred_skills: job.preferredSkills || [],
    experience_level: job.experienceLevel || null,
    employment_type: job.employmentType || null,
    location: job.location || null,
    department: job.department || null,
    salary_min: toNumberOrNull(job.salaryMin),
    salary_max: toNumberOrNull(job.salaryMax),
    status: job.status || 'Active',
    is_active: (job.status || 'Active') === 'Active',
});

/* ─────────────────────────────────────────────────────────────
 *  API calls — transforms applied at the boundary
 * ───────────────────────────────────────────────────────────── */

/** Fetch all jobs (GET /api/jobs) — candidate counts are computed by the backend */
export const getJobs = async () => {
    const response = await apiFetch('/api/jobs');
    if (!response.ok) throw new Error('Failed to fetch jobs');
    const rawJobs = await response.json();
    return rawJobs.map(transformJobFromAPI);
};

/** Only "no such thing" answers count as missing; anything else is an outage, not a deletion */
const loadError = (response, message) => Object.assign(new Error(message), { notFound: [400, 403, 404].includes(response.status) });

/** Fetch a single job by ID (GET /api/jobs/:id) */
export const getJob = async (jobId) => {
    const response = await apiFetch(`/api/jobs/${jobId}`);
    if (!response.ok) throw loadError(response, 'Failed to fetch job');
    return transformJobFromAPI(await response.json());
};

// The last job sent without an answer. Sending the same form again reuses its key, so the
// backend returns the job it may already have made instead of making a second one.
let unanswered = null;
// Not crypto.randomUUID: that needs https, and self-hosted setups can be plain http
const newKey = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, '0')).join('');

/** Create a new job (POST /api/jobs) */
export const createJob = async (jobData) => {
    const body = JSON.stringify(transformJobToAPI(jobData));
    if (unanswered?.body !== body) unanswered = { body, key: newKey() };
    const response = await apiFetch('/api/jobs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Idempotency-Key': unanswered.key },
        body,
    });
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(errorDetail(err.detail) || 'Failed to create job');
    }
    const rawJob = await response.json();
    unanswered = null;
    return transformJobFromAPI(rawJob);
};

/** Update an existing job (PUT /api/jobs/:id); `jobData.version` makes it fail (`conflict`) if someone else saved since */
export const updateJob = async (jobId, jobData) => {
    const response = await apiFetch(`/api/jobs/${jobId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...transformJobToAPI(jobData), version: jobData.version ?? null }),
    });
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw Object.assign(new Error(errorDetail(err.detail) || 'Failed to update job'), { conflict: response.status === 409 });
    }
    const rawJob = await response.json();
    return transformJobFromAPI(rawJob);
};

/** Delete a job (DELETE /api/jobs/:id) */
export const deleteJob = async (jobId) => {
    const response = await apiFetch(`/api/jobs/${jobId}`, {
        method: 'DELETE',
    });
    if (!response.ok) throw new Error('Failed to delete job');
    return response.json();
};

/** Permanently remove a candidate from a job (DELETE /api/v1/jobs/:jobId/candidates/:candidateId) */
export const deleteCandidate = async (jobId, candidateId) => {
    const response = await apiFetch(`/api/v1/jobs/${jobId}/candidates/${candidateId}`, { method: 'DELETE' });
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(errorDetail(err.detail) || 'Failed to remove candidate');
    }
    return response.json();
};

/** Download everything stored about a candidate as a zip (subject access request) */
export const exportCandidate = async (jobId, candidateId) => {
    const response = await apiFetch(`/api/v1/jobs/${jobId}/candidates/${candidateId}/export`);
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(err.detail || 'Failed to export candidate data');
    }
    saveAs(await response.blob(), `candidate-${candidateId}.zip`);
};

const saveAs = (blob, name) => {
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = name;
    a.click();
    URL.revokeObjectURL(url);
};

/** Download the original resume file (only when candidate.originalFile is set) */
export const downloadResumeFile = async (jobId, candidateId, name) => {
    const response = await apiFetch(`/api/v1/jobs/${jobId}/candidates/${candidateId}/resume-file`);
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(errorDetail(err.detail) || 'Failed to download the resume');
    }
    saveAs(await response.blob(), name);
};

/** Set the job's hiring team (PUT /api/jobs/:id/team) */
export const setJobTeam = async (jobId, teamUids) => {
    const response = await apiFetch(`/api/jobs/${jobId}/team`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ team_uids: teamUids }),
    });
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(errorDetail(err.detail) || 'Failed to update the hiring team');
    }
    return transformJobFromAPI(await response.json());
};

/** Blind screening for one job: true, false, or null for the workspace setting (owners/admins) */
export const setJobBlindScreening = async (jobId, value) => {
    const response = await apiFetch(`/api/jobs/${jobId}/blind-screening`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ blind_screening: value }),
    });
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(err.detail || 'Failed to change blind screening');
    }
    return transformJobFromAPI(await response.json());
};

/** Show a masked candidate's identity to everyone on the job; the server records who and when */
export const revealCandidateIdentity = async (jobId, candidateId) => {
    const response = await apiFetch(`/api/v1/jobs/${jobId}/candidates/${candidateId}/reveal`, { method: 'POST' });
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(err.detail || 'Failed to reveal the identity');
    }
    return response.json();
};

/* ─────────────────────────────────────────────────────────────
 *  Candidate API calls
 *  These live under /api/v1/jobs (different prefix from jobs CRUD)
 * ───────────────────────────────────────────────────────────── */

const CANDIDATE_PAGE = 500;

/** Every candidate of a job (GET /api/v1/jobs/:id/candidates), fetched a page at a time so
 *  no single request is huge and jobs with more than one page are complete. */
export const getJobCandidates = async (jobId) => {
    const rows = [];
    const seen = new Set();
    let after = null;
    for (;;) {
        // Cursor paging: candidates added or removed meanwhile neither shift nor drop later pages
        const cursor = after ? `&after=${encodeURIComponent(after)}` : '';
        const response = await apiFetch(`/api/v1/jobs/${jobId}/candidates?limit=${CANDIDATE_PAGE}${cursor}`);
        if (!response.ok) throw loadError(response, 'Failed to fetch candidates');
        const data = await response.json();
        // Defensive: never list anyone twice
        for (const c of data.candidates || []) {
            if (!seen.has(c.candidate_id)) {
                seen.add(c.candidate_id);
                rows.push(c);
            }
        }
        if (data.next == null || !(data.candidates || []).length) break;
        after = data.next;
    }
    return rows.map(transformCandidateFromAPI);
};

// null (shown as "—") for anything that isn't a number: a missing score is not 0%
const pct = (v) => (v == null || v === '' || !Number.isFinite(Number(v)) ? null : Math.max(0, Math.min(100, Math.round(Number(v)))));
const strings = (v) => (Array.isArray(v) ? v.filter(Boolean).map(String) : []);

const transformCandidateFromAPI = (c) => ({
    id: c.candidate_id,
    name: c.name || 'Unknown candidate',
    email: c.email || '',
    phone: c.phone || '',
    status: normalizeStatus(c.status),
    applicationDate: c.application_date,
    // All scores are 0–100
    jdMatchScore: pct(c.jd_match_score),
    githubScore: pct(c.github_score),
    // null = no source could be checked (shown as "—", not 0%)
    verificationScore: pct(c.verification_score),
    // 'not_checked': shortlist mode left the external checks for later (Verify runs them)
    verificationState: c.verification_state || null,
    sourcesUsed: strings(c.sources_used),
    missingRequiredSkills: strings(c.missing_required_skills),
    interviewScore: pct(c.interview_score),
    interviewedAt: c.interviewed_at || null,
    interviewOutdated: Boolean(c.interview_outdated),
    possibleDuplicate: Boolean(c.possible_duplicate),
    scoreDetails: c.score_details || {},
    filename: c.filename,
    // Name of the uploaded file when it was kept and can be downloaded, else null
    originalFile: c.original_file || null,
    verificationStatus: c.verification_status
        ? { ...c.verification_status, discrepancies: (c.verification_status.discrepancies || []).map(transformDiscrepancy).filter(Boolean) }
        : null,
    skillMatches: c.skill_matches || [],
    skills: strings(c.skills),
    education: strings(c.education),
    experience: strings(c.experience),
    githubUrl: c.github_url || null,
    linkedinUrl: c.linkedin_url || null,
    hasCoverLetter: !!c.has_cover_letter,
    // { action: 'delete' | 'anonymise', dueAt } when the workspace retention policy applies
    retention: c.retention ? { action: c.retention.action, dueAt: c.retention.due_at } : null,
    anonymized: !!c.anonymized,
    // Blind screening: the server already masked name, contacts, links and schools
    identityHidden: !!c.identity_hidden,
    identityRevealed: c.identity_revealed || null,
    // Resume text a reader can't see (invisible, white or tiny); left out of parsing and scoring
    hiddenText: c.hidden_text && Number(c.hidden_text.chars) > 0
        ? { chars: Number(c.hidden_text.chars), excerpt: String(c.hidden_text.excerpt || '') }
        : null,
    // Work dates that can't be right, e.g. "2031 to 2035: starts in the future"
    dateProblems: Array.isArray(c.date_problems) ? c.date_problems.map(String) : [],
    // Set when the hidden-text check couldn't run, so nothing was scored automatically
    scoreNote: c.score_note ? String(c.score_note) : null,
    codingProfiles: Array.isArray(c.coding_profiles) ? c.coding_profiles.map(transformCodingProfile) : [],
    portfolios: Array.isArray(c.portfolios) ? c.portfolios.map(transformPortfolio) : [],
    portfolioSkillEvidence: Array.isArray(c.portfolio_skill_evidence)
        ? c.portfolio_skill_evidence.filter((e) => e && e.skill).map((e) => ({ skill: String(e.skill), sources: strings(e.sources) }))
        : [],
});

// Fields are already camelCase (verification model); LinkedIn's actual value is linkedinValue
const transformDiscrepancy = (d) => {
    if (!d || typeof d !== 'object') return null;
    const description = d.description || d.field;
    if (!description) return null;
    return {
        field: d.field || null,
        source: d.source || null,
        severity: d.severity || 'minor',
        description: String(description),
        resumeValue: d.resumeValue ?? null,
        actualValue: d.actualValue ?? d.linkedinValue ?? null,
    };
};

const numOrNull = (v) => (v == null || Number.isNaN(Number(v)) ? null : Number(v));

const transformCodingProfile = (p) => ({
    platform: p.platform,
    handle: p.handle,
    // Built by the backend from a validated handle; https only
    profileUrl: typeof p.profile_url === 'string' && p.profile_url.startsWith('https://') ? p.profile_url : null,
    status: p.status || 'pending',
    name: p.name || null,
    rating: numOrNull(p.rating),
    maxRating: numOrNull(p.max_rating),
    title: p.title || null,
    maxTitle: p.max_title || null,
    stars: numOrNull(p.stars),
    problemsSolved: numOrNull(p.problems_solved),
    contests: numOrNull(p.contests),
    issues: strings(p.issues),
});

const httpsOrNull = (url) => (typeof url === 'string' && url.startsWith('https://') ? url : null);
const counts = (o) => (o && typeof o === 'object'
    ? Object.fromEntries(Object.entries(o).filter(([, v]) => numOrNull(v) != null).map(([k, v]) => [k, numOrNull(v)]))
    : {});

// Behance, Dribbble, personal website, Kaggle, Stack Overflow. All text is candidate-controlled: render as plain text.
const transformPortfolio = (p) => ({
    platform: p.platform,
    handle: p.handle,
    // Built by the backend from a validated handle or URL; https only
    profileUrl: httpsOrNull(p.profile_url),
    status: p.status || 'pending',
    name: p.name || null,
    headline: p.headline || null,
    followers: numOrNull(p.followers),
    appreciations: numOrNull(p.appreciations),
    reputation: numOrNull(p.reputation),
    badges: counts(p.badges),
    topTags: strings(p.top_tags),
    tiers: p.tiers && typeof p.tiers === 'object'
        ? Object.fromEntries(Object.entries(p.tiers).filter(([, v]) => typeof v === 'string'))
        : {},
    medals: counts(p.medals),
    competitions: numOrNull(p.competitions),
    projects: (Array.isArray(p.projects) ? p.projects : [])
        .filter((pr) => pr && pr.title)
        .map((pr) => ({ title: String(pr.title), tools: strings(pr.tools), dates: pr.dates || null, url: httpsOrNull(pr.url) })),
    skills: strings(p.skills),
    issues: strings(p.issues),
    note: p.note || null,
});

/** One candidate of a job (the list endpoint is the only candidate source) */
export const getJobCandidate = async (jobId, candidateId) => {
    const candidates = await getJobCandidates(jobId);
    const candidate = candidates.find(c => c.id === candidateId);
    if (!candidate) throw Object.assign(new Error('Candidate not found for this job'), { notFound: true });
    return candidate;
};

const UPLOAD_BATCH_SIZE = 10;

/**
 * Upload resumes (POST /api/v1/jobs/:id/upload).
 * Sent in small batches so large selections (50-100+ files) stay under
 * request-size limits of proxies/hosts; onProgress(uploaded, total) after each batch.
 */
export const uploadResumes = async (jobId, files, onProgress) => {
    const list = Array.from(files);
    const saved = [];
    const skipped = [];
    let sent = 0;
    for (let i = 0; i < list.length; i += UPLOAD_BATCH_SIZE) {
        const formData = new FormData();
        list.slice(i, i + UPLOAD_BATCH_SIZE).forEach(f => formData.append('files', f));
        const response = await apiFetch(`/api/v1/jobs/${jobId}/upload`, {
            method: 'POST',
            body: formData,
        });
        if (!response.ok) {
            const err = await response.json().catch(() => ({}));
            const reason = errorDetail(err.detail) || `Upload failed after ${saved.length} of ${list.length} files`;
            // A batch where no file could be used: the other batches still go
            if (![400, 413].includes(response.status) || list.length <= UPLOAD_BATCH_SIZE) throw new Error(reason);
            skipped.push(...list.slice(i, i + UPLOAD_BATCH_SIZE).map((f) => ({ filename: f.name, reason })));
            sent += Math.min(UPLOAD_BATCH_SIZE, list.length - i);
            continue;
        }
        const data = await response.json();
        saved.push(...(data.saved || []));
        skipped.push(...(data.skipped || []));
        sent += Math.min(UPLOAD_BATCH_SIZE, list.length - i);
        if (onProgress) onProgress(sent, list.length);
    }
    return { status: 'accepted', saved, skipped };
};

/** Resume processing progress (GET /api/v1/jobs/:id/tasks) */
export const getJobTasks = async (jobId, { signal } = {}) => {
    const response = await apiFetch(`/api/v1/jobs/${jobId}/tasks`, { signal });
    if (!response.ok) throw new Error('Failed to fetch processing status');
    return response.json();
};

/** Update candidate status (PUT /api/v1/jobs/:jobId/candidates/:candidateId/status) */
/** Decision history for the dossier, newest first: [{ status, at, source: human|ai|system|null, by, legacy }] */
export const getStatusHistory = async (jobId, candidateId) => {
    const response = await apiFetch(`/api/v1/jobs/${jobId}/candidates/${candidateId}/history`);
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(err.detail || 'Failed to load the decision history');
    }
    return (await response.json()).history;
};

export const updateCandidateStatus = async (jobId, candidateId, status) => {
    const response = await apiFetch(
        `/api/v1/jobs/${jobId}/candidates/${candidateId}/status`,
        {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ status }),
        }
    );
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(errorDetail(err.detail) || 'Failed to update status');
    }
    return response.json();
};

/**
 * Fetch AI-generated interview questions (GET /api/jobs/:jobId/candidates/:candidateId/interview-questions).
 * The result's `stale` is true when the cover letter changed after the questions were made;
 * regenerate=true makes new ones (one AI call).
 */
export const getInterviewQuestions = async (jobId, candidateId, regenerate = false) => {
    const response = await apiFetch(
        `/api/jobs/${jobId}/candidates/${candidateId}/interview-questions${regenerate ? '?regenerate=true' : ''}`,
        { timeout: 150_000 }, // the AI writes them during this request
    );
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(errorDetail(err.detail) || 'Failed to fetch interview questions');
    }
    return response.json();
};

/** Submit interview evaluation (POST /api/jobs/:jobId/candidates/:candidateId/evaluation) */
export const submitEvaluation = async (jobId, candidateId, evaluationData) => {
    const response = await apiFetch(
        `/api/jobs/${jobId}/candidates/${candidateId}/evaluation`,
        {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(evaluationData),
        }
    );
    if (!response.ok) throw new Error('Failed to submit evaluation');
    return response.json();
};

/** The last submitted evaluation, or null (GET /api/jobs/:jobId/candidates/:candidateId/evaluation) */
export const getEvaluation = async (jobId, candidateId) => {
    const response = await apiFetch(`/api/jobs/${jobId}/candidates/${candidateId}/evaluation`);
    if (response.status === 404) return null;
    if (!response.ok) throw new Error('Failed to fetch evaluation');
    return (await response.json()).evaluation;
};

/** AI Fact Checker (POST /api/fact-checker/:candidateId) */
// jobId: the job the interviewer is in; its application's resume is the one checked
export const factCheck = async (candidateId, message, candidateName, jobId) => {
    const response = await apiFetch(
        `/api/fact-checker/${candidateId}`,
        {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            // The backend caps candidate_name at 120 characters, counted by code point
            // (Python len); Array.from splits by code point so emoji aren't cut in half
            body: JSON.stringify({ message, candidate_name: Array.from(candidateName || '').slice(0, 120).join(''), job_id: jobId || null }),
        }
    );
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(errorDetail(err.detail) || 'Something went wrong while checking that claim. Please try again.');
    }
    return response.json();
};

/** Write a job description with AI (POST /api/jobs/generate-description); nothing is saved */
export const generateJobDescription = async ({ title, seniority, location, employmentType, notes, mustHaveSkills, tone }) => {
    const response = await apiFetch('/api/jobs/generate-description', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            job_title: title,
            seniority: seniority || null,
            location: location || null,
            employment_type: employmentType || null,
            notes: notes || null,
            must_have_skills: mustHaveSkills || [],
            tone: tone || 'neutral',
        }),
    });
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(errorDetail(err.detail) || 'Could not write the job description. Please try again.');
    }
    const d = await response.json();
    return {
        description: d.job_description || '',
        requiredSkills: d.required_skills || [],
        preferredSkills: d.preferred_skills || [],
        inclusiveLanguageNotes: d.inclusive_language_notes || [],
    };
};

/* ─────────────────────────────────────────────────────────────
 *  Cover letter of one application (/api/v1/jobs/:jobId/candidates/:candidateId/cover-letter)
 * ───────────────────────────────────────────────────────────── */

const transformCoverLetter = (l) => (l ? {
    text: l.text || '',
    truncated: !!l.truncated,
    source: l.source,
    filename: l.filename || null,
    uploadedAt: l.uploaded_at,
    analysisStatus: l.analysis_status,
    analysisError: l.analysis_error || null,
    analysis: l.analysis ? {
        summary: l.analysis.summary || '',
        fit: {
            specificity: l.analysis.fit?.specificity || null,
            addressesRole: l.analysis.fit?.addresses_role ?? null,
            requirementsAddressed: strings(l.analysis.fit?.requirements_addressed),
            notes: l.analysis.fit?.notes || '',
        },
        contradictions: (l.analysis.contradictions || []).map((c) => ({
            topic: c.topic, letterClaim: c.letter_claim, resumeSays: c.resume_says, severity: c.severity,
        })),
        probePoints: strings(l.analysis.probe_points),
    } : null,
} : null);

const coverLetterUrl = (jobId, candidateId) => `/api/v1/jobs/${jobId}/candidates/${candidateId}/cover-letter`;

const coverLetterRequest = async (path, options, fallback) => {
    const response = await apiFetch(path, options);
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(errorDetail(err.detail) || fallback);
    }
    return transformCoverLetter((await response.json()).cover_letter);
};

export const getCoverLetter = (jobId, candidateId) =>
    coverLetterRequest(coverLetterUrl(jobId, candidateId), {}, 'Could not load the cover letter');

/** Attach a file (File) or pasted text (string); replaces any existing letter */
export const attachCoverLetter = (jobId, candidateId, fileOrText) => {
    let options;
    if (typeof fileOrText === 'string') {
        options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text: fileOrText }) };
    } else {
        const formData = new FormData();
        formData.append('file', fileOrText);
        options = { method: 'POST', body: formData };
    }
    return coverLetterRequest(coverLetterUrl(jobId, candidateId), options, 'Could not attach the cover letter');
};

export const retryCoverLetterAnalysis = (jobId, candidateId) =>
    coverLetterRequest(`${coverLetterUrl(jobId, candidateId)}/analysis`, { method: 'POST' }, 'Could not analyse the cover letter');

export const deleteCoverLetter = async (jobId, candidateId) => {
    const response = await apiFetch(coverLetterUrl(jobId, candidateId), { method: 'DELETE' });
    if (!response.ok) throw new Error('Could not remove the cover letter');
};

/* ─────────────────────────────────────────────────────────────
 *  Project reviews (deployed projects visited and rated by AI on demand)
 *  All text is candidate- or model-controlled: render as plain text.
 * ───────────────────────────────────────────────────────────── */
// Project links were validated by the backend (public http/https only); nothing else is used as an href
const webUrlOrNull = (url) => (typeof url === 'string' && /^https?:\/\//i.test(url) ? url : null);
const verdict = (v, key) => (v && typeof v === 'object' ? { verdict: String(v.verdict || ''), text: String(v[key] || '') } : null);

const transformProjectReview = (r) => {
    if (!r || typeof r !== 'object') return null;
    const ratings = r.ratings && typeof r.ratings === 'object' ? r.ratings : {};
    return {
        whatItDoes: String(r.what_it_does || ''),
        live: verdict(r.live_and_working, 'reason'),
        matchesClaim: verdict(r.matches_claim, 'details'),
        ownership: verdict(r.ownership_evidence, 'details'),
        ratings: ['working', 'polish', 'technical_depth', 'originality']
            .filter((k) => ratings[k])
            .map((k) => ({ key: k, score: numOrNull(ratings[k].score), reason: String(ratings[k].reason || '') })),
        redFlags: strings(r.red_flags),
        interviewQuestions: strings(r.interview_questions),
        jobRelevance: r.job_relevance ? { score: numOrNull(r.job_relevance.score), reason: String(r.job_relevance.reason || '') } : null,
        overall: r.overall ? { score: numOrNull(r.overall.score), justification: String(r.overall.justification || '') } : null,
    };
};

const transformProject = (p) => ({
    id: String(p.id),
    url: webUrlOrNull(p.url),
    name: String(p.name || ''),
    sourceLabel: String(p.source_label || 'Resume'),
    mention: String(p.mention || ''),
    reviewable: Boolean(p.reviewable),
    note: p.note || null,
    selected: Boolean(p.selected),
    state: p.state || null,
    siteStatus: p.site_status || null,
    siteNote: p.site_note || null,
    pages: (Array.isArray(p.pages) ? p.pages : []).map((pg) => ({ url: webUrlOrNull(pg.url), title: pg.title || '', failed: Boolean(pg.failed) })),
    // Only our own stored JPEG thumbnail, as a data URL
    screenshot: typeof p.screenshot === 'string' && p.screenshot.startsWith('data:image/jpeg;base64,') ? p.screenshot : null,
    screenshotNote: p.screenshot_note || null,
    review: transformProjectReview(p.review),
    reviewStatus: p.review_status || null,
    reviewNote: p.review_note || null,
});

/** Discovered projects and the latest review (GET /api/v1/jobs/:jobId/candidates/:candidateId/project-reviews) */
export const getProjectReviews = async (jobId, candidateId, { signal } = {}) => {
    const response = await apiFetch(`/api/v1/jobs/${jobId}/candidates/${candidateId}/project-reviews`, { signal });
    if (!response.ok) throw new Error('Could not load project reviews');
    const d = await response.json();
    return {
        firecrawlConfigured: Boolean(d.firecrawl_configured),
        maxProjects: numOrNull(d.max_projects) ?? 3,
        maxPages: numOrNull(d.max_pages) ?? 3,
        projects: (Array.isArray(d.projects) ? d.projects : []).map(transformProject),
        review: d.review ? {
            status: d.review.status,
            error: d.review.error || null,
            requestedBy: d.review.requested_by || null,
            requestedAt: d.review.requested_at || null,
            reviewedAt: d.review.reviewed_at || null,
            otherJob: Boolean(d.review.other_job),
            projects: (Array.isArray(d.review.projects) ? d.review.projects : []).map(transformProject),
        } : null,
        discrepancies: (Array.isArray(d.discrepancies) ? d.discrepancies : []).map(transformDiscrepancy).filter(Boolean),
    };
};

/** Review status and a version that changes as projects move on; polled while a review runs */
export const getProjectReviewStatus = async (jobId, candidateId, { signal } = {}) => {
    const response = await apiFetch(`/api/v1/jobs/${jobId}/candidates/${candidateId}/project-reviews/status`, { signal });
    if (!response.ok) throw new Error('Could not load project reviews');
    return response.json();
};

/** Verify one candidate again; by default only the sources that couldn't be checked (POST .../verify) */
export const startVerification = async (jobId, candidateId, { full = false } = {}) => {
    const response = await apiFetch(
        `/api/v1/jobs/${jobId}/candidates/${candidateId}/verify${full ? '?full=true' : ''}`,
        { method: 'POST' },
    );
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(typeof err.detail === 'string' ? err.detail : 'Could not start verification');
    }
    return response.json();
};

/** State of the candidate's latest Verify run: { status, error } (GET .../verify) */
export const getVerificationProgress = async (jobId, candidateId) => {
    const response = await apiFetch(`/api/v1/jobs/${jobId}/candidates/${candidateId}/verify`);
    if (!response.ok) throw new Error('Could not check verification progress');
    return response.json();
};

/** Start a review, or with retry re-run only the AI step (POST .../project-reviews) */
export const startProjectReviews = async (jobId, candidateId, { retry = false } = {}) => {
    const response = await apiFetch(
        `/api/v1/jobs/${jobId}/candidates/${candidateId}/project-reviews${retry ? '?retry=true' : ''}`,
        { method: 'POST' },
    );
    if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(errorDetail(err.detail) || 'Could not start the project review');
    }
    return response.json();
};
