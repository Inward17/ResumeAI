import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const getOrgMock = vi.fn();
vi.mock('../services/orgService', () => ({ getOrg: (...args) => getOrgMock(...args) }));

import { forgetOrg, usePermissions } from '../lib/permissions';

describe('usePermissions', () => {
  beforeEach(() => {
    forgetOrg();
    getOrgMock.mockReset();
  });

  it('marks restricted roles and checks permissions after loading org', async () => {
    getOrgMock.mockResolvedValue({
      role: 'interviewer',
      permissions: ['candidate.view', 'evaluation.write'],
    });

    const { result } = renderHook(() => usePermissions());
    await waitFor(() => expect(result.current.loaded).toBe(true));

    expect(result.current.role).toBe('interviewer');
    expect(result.current.restricted).toBe(true);
    expect(result.current.can('candidate.view')).toBe(true);
    expect(result.current.can('job.delete')).toBe(false);
  });

  it('refreshes cached permissions when resumeai:org event fires', async () => {
    getOrgMock
      .mockResolvedValueOnce({ role: 'member', permissions: ['candidate.view', 'job.create'] })
      .mockResolvedValueOnce({ role: 'owner', permissions: ['candidate.view', 'job.create', 'audit.view'] });

    const { result } = renderHook(() => usePermissions());
    await waitFor(() => expect(result.current.role).toBe('member'));
    expect(result.current.can('audit.view')).toBe(false);

    act(() => {
      window.dispatchEvent(new Event('resumeai:org'));
    });

    await waitFor(() => expect(result.current.role).toBe('owner'));
    expect(result.current.can('audit.view')).toBe(true);
    expect(result.current.restricted).toBe(false);
  });
});
