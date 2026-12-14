import http from 'k6/http';
import { check, sleep } from 'k6';
import { Trend, Rate } from 'k6/metrics';

const BASE_URL = (__ENV.BASE_URL || 'http://127.0.0.1:8011').replace(/\/$/, '');
const AUTH_TOKEN = __ENV.LOADTEST_AUTH_TOKEN || '';
const API_KEY = __ENV.LOADTEST_API_KEY || '';

const healthDuration = new Trend('endpoint_health_ms', true);
const jobsDuration = new Trend('endpoint_jobs_ms', true);
const candidatesDuration = new Trend('endpoint_candidates_ms', true);
const tasksDuration = new Trend('endpoint_tasks_ms', true);
const reportsDuration = new Trend('endpoint_reports_ms', true);
const uploadDuration = new Trend('endpoint_upload_ms', true);
const errorRate = new Rate('app_errors');

const SAMPLE_RESUME =
  'Jane Doe\n' +
  'Senior Backend Engineer\n' +
  'Skills: Python, FastAPI, MongoDB, Docker, Redis\n' +
  'Experience: 6 years building distributed APIs.\n';

function authHeaders(extra = {}) {
  const headers = { ...extra };
  if (AUTH_TOKEN) headers.Authorization = `Bearer ${AUTH_TOKEN}`;
  if (API_KEY) headers['X-API-Key'] = API_KEY;
  return headers;
}

export const options = {
  scenarios: {
    read_and_poll: {
      executor: 'ramping-vus',
      exec: 'readAndPoll',
      startVUs: 5,
      stages: [
        { duration: '10s', target: 15 },
        { duration: '15s', target: 35 },
        { duration: '10s', target: 50 },
        { duration: '5s', target: 0 },
      ],
      gracefulRampDown: '3s',
    },
    upload_burst: {
      executor: 'constant-vus',
      exec: 'uploadResume',
      vus: 8,
      duration: '15s',
      startTime: '15s',
    },
  },
  thresholds: {
    http_req_failed: ['rate<0.01'],
    http_req_duration: ['p(95)<500'],
  },
};

export function setup() {
  // Seed sample candidates (for realistic read/report load) and a regular job (for 202 uploads).
  let readJobId = null;
  const sampleRes = http.post(`${BASE_URL}/api/onboarding/sample`, null, {
    headers: authHeaders(),
    timeout: '15s',
  });
  if (sampleRes.status === 200 || sampleRes.status === 201) {
    try {
      const body = sampleRes.json();
      readJobId = body.job_id || (body.job && body.job.job_id);
    } catch (_) {}
  }

  const jobPayload = JSON.stringify({
    job_title: 'Load Test Backend Engineer',
    job_description: 'Build scalable Python, FastAPI, and MongoDB services.',
    required_skills: ['Python', 'FastAPI', 'MongoDB'],
    preferred_skills: ['Docker', 'Redis'],
  });
  const createRes = http.post(`${BASE_URL}/api/jobs`, jobPayload, {
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    timeout: '30s',
  });
  let uploadJobId = null;
  if (createRes.status === 200 || createRes.status === 201) {
    try {
      const body = createRes.json();
      uploadJobId = body.job_id || body.id || body._id;
    } catch (_) {}
  }
  if (!readJobId) readJobId = uploadJobId;
  if (!readJobId || !uploadJobId) {
    throw new Error(`Setup failed (sample=${sampleRes.status}, create=${createRes.status}, body=${createRes.body})`);
  }
  return { readJobId, uploadJobId };
}

export function readAndPoll(data) {
  const { readJobId, uploadJobId } = data;
  const headers = authHeaders();

  const r1 = http.get(`${BASE_URL}/health`, { tags: { name: 'health' } });
  healthDuration.add(r1.timings.duration);
  const ok1 = check(r1, { 'health 200': (r) => r.status === 200 });

  const r2 = http.get(`${BASE_URL}/api/jobs`, { headers, tags: { name: 'jobs_list' } });
  jobsDuration.add(r2.timings.duration);
  const ok2 = check(r2, { 'jobs 200': (r) => r.status === 200 });

  const r3 = http.get(`${BASE_URL}/api/v1/jobs/${readJobId}/candidates`, {
    headers,
    tags: { name: 'candidates_list' },
  });
  candidatesDuration.add(r3.timings.duration);
  const ok3 = check(r3, { 'candidates 200': (r) => r.status === 200 });

  const r4 = http.get(`${BASE_URL}/api/v1/jobs/${uploadJobId}/tasks`, {
    headers,
    tags: { name: 'tasks_poll' },
  });
  tasksDuration.add(r4.timings.duration);
  const ok4 = check(r4, { 'tasks 200': (r) => r.status === 200 });

  const r5 = http.get(`${BASE_URL}/api/reports/overview`, {
    headers,
    tags: { name: 'reports_overview' },
  });
  reportsDuration.add(r5.timings.duration);
  const ok5 = check(r5, { 'reports 200': (r) => r.status === 200 });

  errorRate.add(!(ok1 && ok2 && ok3 && ok4 && ok5));
  sleep(0.2);
}

export function uploadResume(data) {
  const { uploadJobId } = data;
  const payload = {
    files: http.file(SAMPLE_RESUME, `loadtest_${__VU}_${__ITER}.txt`, 'text/plain'),
  };
  const r = http.post(`${BASE_URL}/api/v1/jobs/${uploadJobId}/upload`, payload, {
    headers: authHeaders(),
    tags: { name: 'upload_resume' },
  });
  uploadDuration.add(r.timings.duration);
  const ok = check(r, { 'upload 200/202': (res) => res.status === 200 || res.status === 202 });
  errorRate.add(!ok);
  sleep(0.3);
}
