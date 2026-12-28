import { describe, expect, it } from 'vitest';
import {
  CANDIDATE_STATUSES,
  INTERVIEW_STATUSES,
  JOB_STATUSES,
  JOB_STATUS_STYLES,
  STATUS_STYLES,
  normalizeStatus,
} from '../lib/statuses';

describe('statuses', () => {
  it('defines styles for every candidate and job status', () => {
    for (const status of CANDIDATE_STATUSES) {
      expect(STATUS_STYLES[status]).toBeTruthy();
    }
    for (const status of JOB_STATUSES) {
      expect(JOB_STATUS_STYLES[status]).toBeTruthy();
    }
    for (const status of INTERVIEW_STATUSES) {
      expect(CANDIDATE_STATUSES).toContain(status);
    }
  });

  it('normalizes legacy and mixed-case status values and defaults unknown ones', () => {
    expect(normalizeStatus('new')).toBe('Under Review');
    expect(normalizeStatus('PENDING REVIEW')).toBe('Under Review');
    expect(normalizeStatus('  shortlisted ')).toBe('Shortlisted');
    expect(normalizeStatus('offer')).toBe('Offer');
    expect(normalizeStatus('hired')).toBe('Hired');
    expect(normalizeStatus('rejected')).toBe('Rejected');
    expect(normalizeStatus('unknown-status')).toBe('Under Review');
    expect(normalizeStatus(null)).toBe('Under Review');
  });
});
