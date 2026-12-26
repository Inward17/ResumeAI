import { beforeEach, describe, expect, it, vi } from 'vitest';

const apiFetchMock = vi.fn();
vi.mock('../services/api', async () => {
  const actual = await vi.importActual('../services/api');
  return { ...actual, apiFetch: (...args) => apiFetchMock(...args) };
});

import { createJob, getJobs } from '../services/jobService';

describe('jobService', () => {
  beforeEach(() => {
    apiFetchMock.mockReset();
  });

  it('transforms snake_case API responses to camelCase and keeps nulls as null', async () => {
    apiFetchMock.mockResolvedValue(new Response(JSON.stringify([
      {
        id: 'j1',
        job_title: 'Backend Engineer',
        job_description: 'Build APIs',
        required_skills: ['Python'],
        preferred_skills: [],
        salary_min: null,
        salary_max: 2500000,
        status: 'Draft',
        blind_screening: null,
        is_sample: true,
      },
    ]), { status: 200 }));

    const [job] = await getJobs();
    expect(job.id).toBe('j1');
    expect(job.title).toBe('Backend Engineer');
    expect(job.requirements).toEqual(['Python']);
    expect(job.salaryMin).toBeNull();
    expect(job.salaryMax).toBe(2500000);
    expect(job.blindScreening).toBeNull();
    expect(job.isSample).toBe(true);
    expect(job.status).toBe('Draft');
  });

  it('transforms camelCase payloads to snake_case and surfaces 422 validation errors', async () => {
    apiFetchMock.mockResolvedValueOnce(new Response(JSON.stringify({
      id: 'j2',
      job_title: 'ML Engineer',
      job_description: 'Train models',
      required_skills: ['PyTorch'],
      status: 'Active',
    }), { status: 200 }));

    await createJob({
      title: 'ML Engineer',
      description: 'Train models',
      requirements: ['PyTorch'],
      salaryMin: '',
      status: 'Active',
    });

    const [path, opts] = apiFetchMock.mock.calls[0];
    expect(path).toBe('/api/jobs');
    expect(opts.method).toBe('POST');
    expect(JSON.parse(opts.body)).toMatchObject({
      job_title: 'ML Engineer',
      job_description: 'Train models',
      required_skills: ['PyTorch'],
      salary_min: null,
      is_active: true,
    });

    apiFetchMock.mockResolvedValueOnce(new Response(JSON.stringify({
      detail: [{ loc: ['body', 'job_title'], msg: 'Field required' }],
    }), { status: 422 }));

    await expect(createJob({ title: '', description: '' })).rejects.toThrow('job title: Field required');
  });
});
