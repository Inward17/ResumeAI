/**
 * In-browser fake of the backend API for the e2e tests. Responses use the backend's
 * snake_case shapes so the app's own service-layer transforms run. Fixture data is
 * fictional (example.com). Requests nothing handles get a 404 and are listed in
 * `api.unhandled`, so a test can tell a missing mock from a real failure.
 */
export const API_URL = 'http://api.e2e.test';

const JOB_ID = 'job-1';

export const job = (over = {}) => ({
  id: JOB_ID,
  job_title: 'Backend Engineer',
  job_description: 'Builds and runs the payments API in Python.',
  required_skills: ['Python', 'PostgreSQL'],
  preferred_skills: [],
  employment_type: 'Full-time',
  location: 'Remote',
  department: 'Engineering',
  status: 'Active',
  is_active: true,
  total_candidates: 3,
  screened: 3,
  shortlisted: 1,
  posted_at: '2026-11-20T10:00:00Z',
  team_uids: [],
  ...over,
});

export const candidate = (over) => ({
  status: 'Under Review',
  application_date: '2026-11-25T10:00:00Z',
  jd_match_score: null,
  github_score: null,
  verification_score: null,
  interview_score: null,
  score_details: {},
  skill_matches: [],
  skills: ['Python'],
  education: [],
  experience: [],
  verification_status: null,
  coding_profiles: [],
  portfolios: [],
  portfolio_skill_evidence: [],
  has_cover_letter: false,
  ...over,
});

// Sort orders differ on purpose: match = Cara, Asha, Ben; credibility = Asha, Cara, Ben; name = Asha, Ben, Cara.
// Ben has no scores at all: every screen must show "—" for him and leave him out of averages.
export const candidates = () => [
  candidate({ candidate_id: 'c-asha', name: 'Asha Example', email: 'asha@example.com', jd_match_score: 45, verification_score: 71,
    skill_matches: [{ skill: 'Python', score: 6.5 }, { skill: 'PostgreSQL', score: 4 }] }),
  candidate({ candidate_id: 'c-ben', name: 'Ben Example', email: 'ben@example.com', status: 'Shortlisted',
    skill_matches: [{ skill: 'Python', score: null }] }),
  candidate({ candidate_id: 'c-cara', name: 'Cara Example', email: 'cara@example.com', status: 'Interview', jd_match_score: 82, verification_score: 40 }),
];

const org = {
  id: 'org-1', name: 'E2E Workspace', role: 'owner', me: 'dev-user', email_delivery: false,
  members: [{ uid: 'dev-user', email: 'dev@localhost', name: 'Local Developer', role: 'owner' }],
  invites: [],
};

export const report = (over = {}) => ({
  totals: { candidates: 3, jobs: 1 },
  partial_data: false, partial_count: 0, truncated: false,
  pain_points: [],
  stuck: { count: 0, threshold_days: 7, candidates: [] },
  overdue_feedback: { count: 0, days: 3, candidates: [] },
  milestones: { first_review: { median_days: 1.5 }, shortlist: { median_days: null }, hire: { median_days: null } },
  funnel: {
    stages: [{ stage: 'Under Review', reached: 3, current: 1 }, { stage: 'Shortlisted', reached: 2, current: 1 }, { stage: 'Interview', reached: 1, current: 1 }],
    conversions: [{ from: 'Under Review', to: 'Shortlisted', rate: 66.7, biggest_drop: false }, { from: 'Shortlisted', to: 'Interview', rate: null, biggest_drop: false }],
    rejected: 0,
  },
  time_in_stage: [{ stage: 'Under Review', median_days: null, p90_days: null, count: 0 }],
  screening: {
    candidates: 3, scored: 0, low_credibility: 0, low_credibility_pct: null, red_flags: 0, red_flags_pct: 0,
    tasks_total: 0, tasks_failed: 0, tasks_failed_pct: null, verification_failures: 0, failure_reasons: [], verification_sources: {},
  },
  jobs: [{ job_id: JOB_ID, title: 'Backend Engineer', status: 'Active', open_days: 14, candidates: 3, shortlisted_pct: null,
    stuck: 0, overdue_feedback: 0, last_activity: null, no_new_candidates: false }],
  ai_usage: { ai_call: { label: 'AI calls', used: 2, limit: 300 } },
  ...over,
});

export const scoringDefaults = () => ({
  role_match: { github: 35, experience: 30, projects: 25, skills: 10 },
  credibility: { github: 50, linkedin: 20, web: 30 },
});

const json = (route, body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

/**
 * Installs the fake API on `page`. `overrides` replaces fixtures: { jobs, candidates, report }.
 * Returns { calls, unhandled, state }: requests seen (method + path + body) and the mutable data.
 */
export async function mockApi(page, overrides = {}) {
  const state = {
    jobs: overrides.jobs ?? [job()],
    candidates: overrides.candidates ?? candidates(),
    report: overrides.report ?? report(),
    scoring: { weights: scoringDefaults(), defaults: scoringDefaults(), can_manage: true, jobs: [], ...overrides.scoring },
  };
  const calls = [];
  const unhandled = [];

  // Only the app and the fake API: block fonts and anything else external so runs are deterministic
  await page.route((url) => !['localhost', new URL(API_URL).hostname].includes(url.hostname), (route) => route.abort());

  await page.route(`${API_URL}/**`, async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const { pathname: p } = url;
    const m = req.method();
    const body = req.postDataJSON?.() ?? null;
    calls.push({ method: m, path: p, query: url.search, body });
    let x;

    if (p === '/api/auth/me') return json(route, { uid: 'dev-user', email: 'dev@localhost' });
    if (p === '/api/org' && m === 'GET') return json(route, org);
    // Onboarding checklist (#118): finished and dismissed, so pages render as before
    if (p === '/api/onboarding' && m === 'GET') return json(route, { steps: [], complete: true, dismissed: true, sample_job_id: null });
    if (p === '/api/org/scoring') {
      if (m === 'PUT') {
        state.scoring.weights = body;
        state.scoring.jobs = [{ id: JOB_ID, title: 'Backend Engineer', candidates: 12, outdated: 12, weights: scoringDefaults() }];
        return json(route, { weights: body, jobs: state.scoring.jobs });
      }
      return json(route, state.scoring);
    }
    if (p === `/api/jobs/${JOB_ID}/rescore`) {
      if (!url.searchParams.get('after')) return json(route, { rescored: 10, failed: 0, next: 'a10' });
      state.scoring.jobs = [];
      return json(route, { rescored: 2, failed: 0, next: null });
    }
    if (p === '/api/org/api-keys' && m === 'GET') return json(route, []);
    if (p === '/api/org/usage') return json(route, { plan: 'Free', workspace: { candidates_this_month: 3, candidates_total: 3, jobs: 1, active_jobs: 1, members: 1, api_keys: 0 } });
    // Observability tab is off unless GRAFANA_URL is set on the server
    if (p === '/api/observability/config') return json(route, { detail: 'Not found' }, 404);
    if (p === '/api/org/ai-usage') {
      return json(route, {
        resets_at: '2026-12-05T00:00:00Z',
        today: { ai_call: { label: 'AI calls', used: 2, limit: 300 }, resume_upload: { label: 'resume uploads', used: 3, limit: 500 } },
        features: {}, providers: [], history: [{ date: '2026-12-03', ai_calls: 2, uploads: 3 }],
      });
    }
    if (p === '/api/org/integrations') return json(route, { keys_enabled: false, providers: [] });
    if (p === '/api/integrations/me') {
      return json(route, {
        calendar: [{ id: 'google', name: 'Google Calendar', configured: false, connection: null }],
        slack: { oauth_configured: false, webhook_allowed: false, connected: false, team: null, channel: null, webhook: false, can_manage: true },
      });
    }
    if (p === '/api/interviews') return json(route, { interviews: [] });

    if (p === '/api/jobs' && m === 'GET') return json(route, state.jobs);
    if (p === '/api/jobs' && m === 'POST') {
      const created = job({ ...body, id: `job-${state.jobs.length + 1}`, total_candidates: 0, screened: 0, shortlisted: 0 });
      state.jobs.unshift(created);
      return json(route, created);
    }
    if ((x = p.match(/^\/api\/jobs\/([^/]+)$/)) && m === 'GET') {
      const found = state.jobs.find((j) => j.id === x[1]);
      return found ? json(route, found) : json(route, { detail: 'Job not found' }, 404);
    }
    if (/^\/api\/jobs\/[^/]+\/scorecard$/.test(p)) return json(route, { scorecard: null });
    if (/^\/api\/jobs\/[^/]+\/scorecard-counts$/.test(p)) return json(route, { counts: {} });
    if (/^\/api\/jobs\/[^/]+\/candidates\/[^/]+\/scorecards$/.test(p)) return json(route, { template: [], mine: null, locked: false, others: [], interviewers: [] });

    if (/^\/api\/v1\/jobs\/[^/]+\/candidates$/.test(p)) {
      // Paged like the backend: limit + after cursor, total, next (null after the last page)
      const after = url.searchParams.get('after');
      const limit = Number(url.searchParams.get('limit') || 1000);
      const start = after ? state.candidates.findIndex((c) => c.candidate_id === after) + 1 : 0;
      const page = state.candidates.slice(start, start + limit);
      const total = state.candidates.length;
      const next = page.length === limit ? page[page.length - 1].candidate_id : null;
      return json(route, { job_id: JOB_ID, candidates: page, total, next });
    }
    if (/^\/api\/v1\/jobs\/[^/]+\/tasks$/.test(p)) {
      const n = state.candidates.length;
      return json(route, { counts: { queued: 0, processing: 0, done: n, failed: 0, total: n }, tasks: [], unpaired_cover_letters: 0 });
    }
    if ((x = p.match(/^\/api\/v1\/jobs\/[^/]+\/candidates\/([^/]+)\/status$/)) && m === 'PUT') {
      const c = state.candidates.find((c) => c.candidate_id === x[1]);
      c.status = body.status;
      return json(route, { success: true, status: body.status });
    }
    if (/^\/api\/v1\/jobs\/[^/]+\/candidates\/[^/]+\/resume-file$/.test(p)) {
      return route.fulfill({ status: 200, contentType: 'application/pdf', body: '%PDF-1.4 fictional' });
    }
    if ((x = p.match(/^\/api\/v1\/jobs\/[^/]+\/candidates\/([^/]+)$/)) && m === 'DELETE') {
      state.candidates = state.candidates.filter((c) => c.candidate_id !== x[1]);
      return json(route, { deleted: true, candidate_purged: true });
    }
    if (/\/project-reviews$/.test(p)) return json(route, { reviews: [], discrepancies: [], max_projects: 3, max_pages: 3 });
    if (/\/cover-letter$/.test(p)) return json(route, { cover_letter: null });
    if (/^\/api\/v1\/jobs\/[^/]+\/candidates\/[^/]+\/history$/.test(p)) return json(route, { history: [] });

    if (p === '/api/reports/overview') return json(route, state.report);

    unhandled.push(`${m} ${p}`);
    return json(route, { detail: `Not mocked: ${m} ${p}` }, 404);
  });

  return { calls, unhandled, state };
}
