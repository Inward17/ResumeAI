/** Organization, team invites, workspace API keys, AI usage, integrations and usage (backend: app/routes/org_routes.py) */
import { apiFetch, errorDetail } from './api';

export const call = async (path, options = {}) => {
    const response = await apiFetch(path, {
        ...options,
        headers: options.body ? { 'Content-Type': 'application/json' } : undefined,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
        const detail = errorDetail(data.detail);
        throw Object.assign(new Error(detail || `Request failed (${response.status})`), { status: response.status });
    }
    return data;
};

export const send = (method, body) => ({ method, body: body ? JSON.stringify(body) : undefined });

export const getOrg = () => call('/api/org');
export const renameOrg = (name) => call('/api/org', send('PATCH', { name }));
export const setBlindScreening = (enabled) => call('/api/org/blind-screening', send('PUT', { enabled }));
export const setVerificationSettings = (mode, threshold) => call('/api/org/verification', send('PUT', { mode, threshold }));
export const changeMemberRole = (uid, role) => call(`/api/org/members/${uid}`, send('PATCH', { role }));
// Permanent: the owner types the workspace name to confirm (backend refuses otherwise)
export const deleteWorkspace = (name) => call('/api/org', send('DELETE', { confirm: name }));
export const switchWorkspace = (orgId) => call('/api/org/switch', send('POST', { org_id: orgId }));
export const transferOwnership = (uid) => call('/api/org/transfer', send('POST', { uid }));
export const removeMember = (uid) => call(`/api/org/members/${uid}`, send('DELETE'));

export const inviteMember = (email, role) => call('/api/org/invites', send('POST', { email, role }));
export const revokeInvite = (id) => call(`/api/org/invites/${id}`, send('DELETE'));
export const previewInvite = (token) => call(`/api/invites/${token}`);
export const acceptInvite = (token) => call(`/api/invites/${token}/accept`, send('POST'));

export const listApiKeys = () => call('/api/org/api-keys');
export const createApiKey = (name) => call('/api/org/api-keys', send('POST', { name }));
export const revokeApiKey = (id) => call(`/api/org/api-keys/${id}`, send('DELETE'));

export const getUsage = (refresh = false) => call(`/api/org/usage${refresh ? '?refresh=true' : ''}`);

// Operators only: 404 when GRAFANA_URL is unset, 403 for everyone not in OBSERVABILITY_ADMIN_EMAILS
export const getObservabilityConfig = () => call('/api/observability/config');

// AI usage and integrations return camelCase (feature names too: interviewQuestions, factChecker, ...)
export const camelize = (v) => {
    if (Array.isArray(v)) return v.map(camelize);
    if (!v || typeof v !== 'object') return v;
    return Object.fromEntries(Object.entries(v).map(([k, x]) => [k.replace(/_([a-z0-9])/g, (_, c) => c.toUpperCase()), camelize(x)]));
};

export const getAiUsage = async (refresh = false) => camelize(await call(`/api/org/ai-usage${refresh ? '?refresh=true' : ''}`));
export const getIntegrations = async (refresh = false) => camelize(await call(`/api/org/integrations${refresh ? '?refresh=true' : ''}`));
export const testIntegration = async (id) => camelize(await call(`/api/org/integrations/${id}/test`, send('POST')));
export const saveProviderKey = async (id, key) => camelize(await call(`/api/org/integrations/${id}`, send('PUT', { key })));
export const removeProviderKey = (id) => call(`/api/org/integrations/${id}`, send('DELETE'));

// Data retention (backend: app/routes/retention_routes.py)
export const getRetention = () => call('/api/org/retention');
export const saveRetention = (policy) => call('/api/org/retention', send('PUT', policy));
export const previewRetention = (policy) => call('/api/org/retention/preview', send('POST', policy));

// Activity (audit log), owners and admins only. filters: { actor, action, candidateId, from, to }
const activityQuery = ({ actor, action, candidateId, from, to } = {}, extra = {}) => {
    const q = new URLSearchParams(extra);
    if (actor) q.set('actor', actor);
    if (action) q.set('action', action);
    if (candidateId) q.set('candidate_id', candidateId.trim());
    if (from) q.set('from', from);
    if (to) q.set('to', to);
    return q;
};
export const getActivity = (filters, skip = 0, limit = 50) =>
    call(`/api/org/activity?${activityQuery(filters, { skip, limit })}`);
export const downloadActivityCsv = async (filters) => {
    const response = await apiFetch(`/api/org/activity/export.csv?${activityQuery(filters)}`);
    if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(errorDetail(data.detail) || `Request failed (${response.status})`);
    }
    const url = URL.createObjectURL(await response.blob());
    const a = document.createElement('a');
    a.href = url;
    a.download = 'resumeai-activity.csv';
    a.click();
    URL.revokeObjectURL(url);
};
// First-run checklist and the sample pipeline (backend: app/routes/onboarding_routes.py)
export const getOnboarding = () => call('/api/onboarding');
export const dismissOnboarding = () => call('/api/onboarding/dismiss', send('POST'));
export const createSampleJob = () => call('/api/onboarding/sample', send('POST'));
export const removeSampleJob = () => call('/api/onboarding/sample', send('DELETE'));

// The signed-in person's own data (backend: app/routes/auth_routes.py)
export const deleteMyAccount = () => call('/api/auth/me', send('DELETE', { confirm: 'DELETE' }));
export const downloadMyData = async () => {
    const data = await call('/api/auth/me/export');
    const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }));
    const a = document.createElement('a');
    a.href = url;
    a.download = 'resumeai-my-data.json';
    a.click();
    URL.revokeObjectURL(url);
};
