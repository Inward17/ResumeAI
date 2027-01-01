/**
 * Public legal pages: /privacy (with the candidate notice template at #candidates) and /terms.
 * TEMPLATES: whoever runs this service must fill in the [bracketed] placeholders and have them reviewed.
 */
import React, { useEffect, useState } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { Check, Copy } from 'lucide-react';
import HireCertLogo from './brand/HireCertLogo';
import { ThemeToggle } from './Sidebar';
import { Button, Card } from './common';

const UPDATED = '[Date]';

const H2 = ({ id, children }) => <h2 id={id} className="mt-10 scroll-mt-6 font-serif text-2xl leading-tight text-ink">{children}</h2>;
const P = ({ children }) => <p className="mt-3 text-sm leading-relaxed text-ink-2">{children}</p>;
const UL = ({ items }) => (
  <ul className="mt-3 list-disc space-y-1.5 pl-5 text-sm leading-relaxed text-ink-2">
    {items.map((x, i) => <li key={i}>{x}</li>)}
  </ul>
);

const LegalPage = ({ title, children }) => {
  const { hash } = useLocation();
  useEffect(() => {
    if (hash) document.getElementById(hash.slice(1))?.scrollIntoView();
  }, [hash]);
  return (
    <div className="min-h-[100dvh] bg-canvas px-4 py-8">
      <div className="mx-auto w-full max-w-3xl">
        <header className="mb-8 flex items-center justify-between">
          <Link to="/" aria-label="Home"><HireCertLogo /></Link>
          <ThemeToggle />
        </header>
        <main>
          <h1 className="font-serif text-4xl leading-tight text-ink">{title}</h1>
          <p className="mt-2 text-xs text-ink-3">Last updated {UPDATED}</p>
          <p className="mt-4 rounded-md border border-warning/40 bg-warning-soft p-3 text-xs text-ink-2">
            Template: text in [brackets] must be filled in by whoever runs this service, and the whole page reviewed
            for their situation, before it is relied on.
          </p>
          {children}
        </main>
        <footer className="mt-12 flex gap-4 border-t border-line pt-4 text-xs text-ink-3">
          <Link to="/privacy" className="hover:underline">Privacy notice</Link>
          <Link to="/terms" className="hover:underline">Terms</Link>
          <Link to="/" className="hover:underline">Home</Link>
        </footer>
      </div>
    </div>
  );
};

export const CANDIDATE_NOTICE = `How we use your application data

[Company name] uses HireCert to help review job applications. When you apply, we store your resume and the details in it (such as your name, contact details, education and work history) and any cover letter you send.

To check the information you gave us, the service may look up public profiles you list, such as GitHub, LinkedIn or a portfolio, and run a public web search. AI tools summarise your resume, compare it with the job and suggest interview questions. They only assist our recruiters: a person reviews every application and makes every decision. No decision about you is made automatically.

We use this data only to assess your application [legal basis: e.g. steps before entering a contract / our legitimate interest in recruiting]. It is processed by HireCert and its service providers, some of them outside your country, under appropriate safeguards. We keep it for [retention period, e.g. 12 months after the role is filled], then delete or anonymise it.

You can ask us for a copy of your data, to correct or delete it, or to object to its use, by writing to [contact email]. You can also complain to your data protection authority.`;

const CopyNotice = () => {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(CANDIDATE_NOTICE);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  };
  return (
    <Button variant="secondary" size="sm" onClick={copy}>
      {copied ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />} {copied ? 'Copied' : 'Copy notice'}
    </Button>
  );
};

export const Privacy = () => (
  <LegalPage title="Privacy notice">
    <P>
      This notice explains how [Company name] ("we"), which runs this HireCert service, handles personal data. Contact:
      [Contact email], [Address]. EU representative: [EU representative if any]. Grievance officer (India): [Name, contact].
    </P>

    <H2 id="roles">Who is responsible for what</H2>
    <UL items={[
      'Candidate data: each hiring workspace (the employer or recruiter using the service) decides why and how candidate data is used, so it is the controller. We process that data on its behalf, as its processor, under its instructions and our data processing terms.',
      'Account data (people who sign in): we are the controller.',
    ]} />

    <H2 id="data">What we collect</H2>
    <UL items={[
      'Account: name, email, profile picture and sign-in provider (from Firebase Authentication / Google), sign-in times.',
      'Workspace: workspace name, members and roles, invitations, API key names (keys are stored only as hashes), settings, integrations, and an activity log of who did what.',
      'Candidates: uploaded resumes and cover letters, the details parsed from them, scores, evaluations, scorecards, interview notes and statuses.',
      'Public profiles fetched for verification: GitHub, LinkedIn, coding and portfolio sites and web search results about the profiles a candidate lists.',
      'Scheduling: interviewers\' busy times, interview times, and calendar or Slack connection details (tokens are encrypted).',
      'Logs and telemetry: ids, counts, statuses and error types needed to run and secure the service. No names, emails or resume text.',
    ]} />

    <H2 id="purposes">Why, and on what legal basis</H2>
    <UL items={[
      'Providing the service to signed-in users: performing our contract with you (GDPR Art. 6(1)(b)); under India\'s DPDP Act, your consent or a legitimate use.',
      'Security, abuse prevention, usage limits and improving reliability: our legitimate interests (Art. 6(1)(f)).',
      'Screening candidates: on the instructions of the hiring workspace, which is responsible for its own legal basis (usually steps before a contract or its legitimate interest in recruiting) and for informing candidates.',
    ]} />

    <H2 id="ai">AI and automated processing</H2>
    <P>
      AI models parse resumes, score how well they match a job, check public profiles, review projects and suggest
      interview questions. These outputs assist people. No decision about a candidate is made automatically: the AI never
      changes a candidate&apos;s status; a person in the hiring workspace does. Scores can be wrong and are shown with the
      evidence behind them so people can check them.
    </P>

    <H2 id="subprocessors">Service providers (subprocessors)</H2>
    <UL items={[
      'MongoDB Atlas: database hosting.',
      'Cloudflare R2: storage of original resume files, where enabled.',
      'Firebase Authentication (Google): sign-in.',
      'Google Gemini: resume parsing and analysis.',
      'Groq: interview questions and fact checks.',
      'Firecrawl and Apify: fetching public profile pages (LinkedIn, portfolios).',
      'DuckDuckGo: public web search.',
      'GitHub API: public repository data.',
      'Composio (Gmail): invitation and interview emails.',
      'Google Calendar and Microsoft 365: interview scheduling, when a user connects them.',
      'Slack: notifications, when a workspace connects it.',
      '[Hosting provider, e.g. Hugging Face / GitHub Pages]: application hosting.',
    ]} />

    <H2 id="transfers">International transfers</H2>
    <P>
      Some providers process data outside your country, including in the United States. Where the law requires it, transfers
      rely on the European Commission&apos;s Standard Contractual Clauses or another valid safeguard. [Adjust to your providers.]
    </P>

    <H2 id="retention">How long we keep data</H2>
    <UL items={[
      'Candidate data: until the hiring workspace removes it, or as its retention policy sets (deleted or anonymised a chosen number of months after a final decision).',
      'Activity log: 730 days, then deleted automatically.',
      'Uploaded files waiting to be processed: deleted when processing ends or the candidate is removed.',
      'Account data: until you delete your account. Activity log entries in workspaces you were part of keep your name until they expire.',
    ]} />

    <H2 id="rights">Your rights</H2>
    <P>
      Depending on where you live, you can ask for access to your data, correction, erasure, restriction, portability, and
      object to processing, and you can complain to a data protection authority. Under India&apos;s DPDP Act you can also
      contact our grievance officer and nominate someone to act for you. We do not sell or share personal data for
      cross-context behavioural advertising (CCPA/CPRA), and we do not use it to train AI models.
    </P>
    <UL items={[
      'Account holders: download your data or delete your account on your Profile page. Workspace owners can delete a workspace in Settings.',
      'Candidates: contact the employer you applied to (the hiring workspace), which controls your data. You can also write to [Contact email] and we will pass your request on and help them answer it.',
    ]} />

    <H2 id="security">Security</H2>
    <P>
      Encrypted connections, verified sign-in tokens on every request, workspace isolation, role-based access, hashed API
      keys, encrypted integration tokens, and an activity log. No system is perfectly secure; tell us about any concern at
      [Contact email].
    </P>

    <H2 id="children">Children</H2>
    <P>The service is not meant for anyone under 18, and we do not knowingly collect their data.</P>

    <H2 id="changes">Changes</H2>
    <P>We will update this page when our practices change and show the date above. Significant changes will be announced in the app.</P>

    <H2 id="candidates">Candidate notice template</H2>
    <P>
      Hiring workspaces must tell candidates how their data is used (GDPR Articles 13 and 14). Copy this short notice into
      your job ads, application form or acknowledgement email, and fill in the brackets.
    </P>
    <Card className="mt-4">
      <div className="flex items-center justify-between border-b border-line px-4 py-2">
        <span className="text-xs font-medium text-ink-3">Candidate notice</span>
        <CopyNotice />
      </div>
      <pre className="whitespace-pre-wrap p-4 font-sans text-sm leading-relaxed text-ink-2">{CANDIDATE_NOTICE}</pre>
    </Card>
  </LegalPage>
);

export const Terms = () => (
  <LegalPage title="Terms of use">
    <P>
      These terms cover the hosted HireCert service run by [Company name] ([Address], [Contact email]). By creating an
      account you agree to them. The HireCert source code (the ResumeAI repository) is licensed separately under the Apache License 2.0; that
      licence covers the code, not your use of this hosted service.
    </P>

    <H2 id="use">Acceptable use</H2>
    <UL items={[
      'You are responsible for having a lawful basis to process the candidate data you upload, and for telling candidates how it is used (a template is in the Privacy notice).',
      'Do not upload special-category data (health, religion, ethnicity, sexual orientation, political opinions, biometric data and the like) or data about children.',
      'Do not make fully automated decisions about candidates. A person must review the evidence and make every hiring decision.',
      'Do not use the service to discriminate unlawfully, to break any law, or to attack, overload or probe the service.',
      'Keep your sign-in and API keys secret, and remove people from your workspace when they leave.',
    ]} />

    <H2 id="ai">AI output</H2>
    <P>
      Scores, summaries, verification results and suggested questions are produced by AI models and automated checks. They
      can be incomplete or wrong. Treat them as input for a human decision, check the evidence, and do not rely on them alone.
    </P>

    <H2 id="data">Your data</H2>
    <P>
      You keep your rights in the data you upload. We process candidate data only to provide the service to your workspace,
      as described in the <Link to="/privacy" className="underline hover:text-ink">Privacy notice</Link>. You can export
      candidate data, delete candidates, set retention policies, and delete your workspace or account at any time.
    </P>

    <H2 id="service">The service</H2>
    <P>
      The service is provided as is and as available, without warranties of any kind, to the extent the law allows. Features
      and limits may change. [Company name] is not liable for indirect or consequential losses, and its total liability is
      limited to [amount], except where the law does not allow such limits.
    </P>

    <H2 id="end">Ending</H2>
    <P>
      You can stop using the service and delete your account whenever you like. We may suspend accounts that break these
      terms. These terms are governed by the laws of [jurisdiction].
    </P>
  </LegalPage>
);
