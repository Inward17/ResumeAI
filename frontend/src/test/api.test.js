import { beforeEach, describe, expect, it, vi } from 'vitest';

const { signOutMock, authMock } = vi.hoisted(() => ({
  signOutMock: vi.fn(() => Promise.resolve()),
  authMock: { currentUser: null },
}));

vi.mock('firebase/auth', () => ({ signOut: signOutMock }));
vi.mock('../firebase', () => ({ auth: authMock }));

import { apiFetch, errorDetail } from '../services/api';

describe('api service', () => {
  beforeEach(() => {
    authMock.currentUser = null;
    signOutMock.mockClear();
  });

  it('attaches the Firebase bearer token when signed in', async () => {
    authMock.currentUser = { getIdToken: vi.fn().mockResolvedValue('tok-123') };
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }));

    await apiFetch('/api/jobs', { headers: { 'X-Custom': 'yes' } });

    const [url, options] = fetchSpy.mock.calls[0];
    expect(url).toMatch(/\/api\/jobs$/);
    expect(options.headers.get('Authorization')).toBe('Bearer tok-123');
    expect(options.headers.get('X-Custom')).toBe('yes');
    expect(signOutMock).not.toHaveBeenCalled();
  });

  it('omits Authorization when signed out', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }));

    await apiFetch('/health');

    expect(fetchSpy.mock.calls[0][1].headers.get('Authorization')).toBeNull();
  });

  it('signs out automatically on 401 responses', async () => {
    authMock.currentUser = { getIdToken: vi.fn().mockResolvedValue('expired-tok') };
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('Unauthorized', { status: 401 }));

    const res = await apiFetch('/api/jobs');

    expect(res.status).toBe(401);
    expect(signOutMock).toHaveBeenCalledWith(authMock);
  });

  it('formats string, FastAPI 422 array, and empty error details', () => {
    expect(errorDetail('Forbidden')).toBe('Forbidden');
    expect(errorDetail([
      { loc: ['body', 'job_title'], msg: 'Field required' },
      { loc: ['body'], msg: 'Invalid payload' },
    ])).toBe('job title: Field required; Invalid payload');
    expect(errorDetail(null)).toBe('');
    expect(errorDetail({})).toBe('');
  });
});
