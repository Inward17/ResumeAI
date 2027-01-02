# Privacy and data protection: where ResumeAI stands

Checked against the EU/UK GDPR, India's Digital Personal Data Protection Act 2023 (DPDP), the California CCPA/CPRA and the EU AI Act, on `main` at a609511 plus the privacy-rights change. This is an engineering review, not legal advice. Laws apply to whoever runs the service and to the workspaces using it; code alone can't make a deployment compliant.

## Roles

| Data | Controller | ResumeAI operator |
|---|---|---|
| Candidate data (resumes, scores, checks, interviews) | The hiring workspace (the customer) | Processor: acts on the workspace's instructions |
| Account data (recruiters, members, API keys, connections) | The operator | Controller |

So the operator needs a Data Processing Agreement (GDPR Art. 28) with each customer and a public subprocessor list. The customer needs a lawful basis for screening and must tell candidates (Art. 13/14).

## Personal data held

| Collection / place | What | How long |
|---|---|---|
| `candidates`, `applications` | Name, email, phone, GitHub/LinkedIn links, resume text, skills, education, experience, projects, scores | Until removed, or the workspace's retention policy (off by default) |
| `upload_files` | Uploaded resume files before processing | Deleted after processing; TTL 48 h by default |
| Cloudflare R2 bucket, `resume_files` (only when the operator configures R2) | Original file of each application's current resume | Until removed with the candidate, job or workspace, or by the retention policy; replaced by a newer upload to the same job |
| `verification_data`, coding/portfolio/project-review results | Public profile data fetched for checks | Removed with the candidate |
| `interviews`, `scorecards`, `evaluations`, cover letters | Interview times, notes, ratings | Removed with the candidate or the job / anonymised by retention |
| `users`, `org_members`, `invites`, `api_keys`, connections | Account email, name, role, encrypted OAuth tokens | Until the account or workspace is deleted |
| `audit_events` | Who did what, ids only | `AUDIT_RETENTION_DAYS` (730) |
| Logs / OpenTelemetry | Request paths (ids redacted), errors | Set by the log/telemetry backend; off by default |

Data minimisation: the parser keeps only name, contact links, skills, education, experience, projects, certifications and achievements. No date of birth, photo, gender or other protected fields are extracted. Blind screening hides identity during review.

## GDPR

| Requirement | Status | Where |
|---|---|---|
| Lawful basis, transparency (Art. 5, 6, 13, 14) | Fixed in this change: privacy notice, terms, copyable candidate notice, upload-area reminder | `/privacy`, `/terms` |
| Right of access / portability (Art. 15, 20) | Candidates: per-candidate JSON export (existing). Accounts: "Download my data" (new) | `GET .../candidates/{id}/export`, `GET /api/auth/me/export` |
| Right to erasure (Art. 17) | Candidates: removal (existing). Accounts: "Delete account" (new). Workspaces: "Delete workspace" (new) | `DELETE .../candidates/{id}`, `DELETE /api/auth/me`, `DELETE /api/org` |
| Rectification (Art. 16) | Partial: re-upload the resume. No field editor | Gap (low) |
| Restriction / objection (Art. 18, 21) | Manual: remove the candidate or stop processing. No "hold" flag | Gap (low) |
| Automated decisions (Art. 22) | OK: AI scores and checks never change a candidate's status; people do. Status history records the source | `status_history`, audit log |
| Storage limitation (Art. 5(1)(e)) | Retention policies (delete or anonymise), upload TTL, audit TTL. Retention is off by default: each workspace should switch it on | Settings > Data retention |
| Security (Art. 32) | RBAC, API keys hashed, provider and OAuth tokens encrypted, per-org isolation, rate limits, bounded extraction, audit log, telemetry redaction | SECURITY.md |
| Records of processing (Art. 30) | This document is the starting point; the operator keeps the formal record | Operator |
| Processor terms and subprocessors (Art. 28) | Subprocessor list in the privacy notice. DPA must be signed with customers | Operator |
| International transfers (Ch. V) | Gemini, Groq, Firecrawl, Apify, Composio and others are US services: needs SCCs/DPF in the DPA | Operator |
| Breach notification (Art. 33, 34) | Process in SECURITY.md; 72 h to the authority | Operator |
| DPIA (Art. 35) | Needed: systematic evaluation of applicants with AI | Operator / each customer |

## India DPDP Act 2023

| Requirement | Status |
|---|---|
| Notice before or at collection | Privacy notice + candidate notice template |
| Consent or legitimate use | Hiring by the workspace (Data Fiduciary); the operator is a Data Processor |
| Rights: access, correction, erasure, grievance, nominee | Export and erasure exist; grievance officer contact is a placeholder in the notice |
| Erase when purpose is served | Retention policies |
| Breach notice to the Board and each affected person | Operator process (SECURITY.md) |

## California CCPA/CPRA

Applicant data is personal information. Notice at collection (candidate notice), right to know/delete/correct (export, removal), no sale or sharing (stated in the notice). Applies to the operator only above the CCPA thresholds.

## EU AI Act

AI used to screen or rank job applicants is high-risk (Annex III, point 4). Most obligations fall on the deployer (the workspace) and the provider (the operator) from August 2026:

| Obligation | Status |
|---|---|
| Human oversight | OK: people decide; scores are advice with evidence shown |
| Transparency to candidates | Candidate notice mentions AI-assisted screening |
| Explainability | Skill-by-skill evidence, source-by-source credibility, missing values shown as "—" not 0 |
| Bias controls | Blind screening, JD inclusive-language notes, scorecards told to ignore protected characteristics |
| Logging | Audit log and status history |
| Risk management, technical documentation, conformity assessment, registration | Operator task before selling in the EU |

## Still open after this change (need the owner, not code)

1. Fill the placeholders in `/privacy` and `/terms` (company, address, contact, grievance officer, EU representative) and have a lawyer review them.
2. Sign a DPA with each customer; get SCCs/DPAs from every subprocessor.
3. Choose and record the Atlas region (EU customers may want EU hosting).
4. Write the DPIA and the AI Act technical documentation.
5. Decide whether retention should be on by default for new workspaces.
6. LinkedIn checks through Firecrawl/Apify: check LinkedIn's terms and the lawful basis before enabling for EU candidates.
