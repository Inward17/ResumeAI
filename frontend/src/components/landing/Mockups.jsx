import React from 'react';
import { Check, Flag, Minus, Globe, FileText, MessageSquareText, Search, Video } from 'lucide-react';
import { Github, Linkedin } from '../BrandIcons';
import { cn } from '../../lib/utils';

/*
 * HTML/CSS stand-ins for real ResumeAI screens on the HireCert landing page.
 * Data is fictional (Candidate A/B/C, example.com). They are illustrations, so
 * they are hidden from screen readers; the text next to each describes it.
 * .hc-ring / .hc-bar / .hc-pop animate when an ancestor is revealed or active
 * (index.css); otherwise they show their final state.
 */

export const Window = ({ title, children, className }) => (
  <div aria-hidden="true"
    className={cn('select-none border border-hc-fg/15 bg-hc-card text-left text-hc-fg shadow-[0_40px_80px_-40px_rgb(0_0_0/0.45)]', className)}>
    <div className="flex items-center gap-3 border-b border-hc-fg/10 px-4 py-2.5">
      <span className="flex gap-1.5">{[0, 1, 2].map((i) => <i key={i} className="h-2 w-2 rounded-full bg-hc-fg/15" />)}</span>
      <span className="truncate text-[0.65rem] font-medium uppercase tracking-[0.16em] text-hc-muted">{title}</span>
    </div>
    <div className="p-4 md:p-5">{children}</div>
  </div>
);

// Score ring, 0-100; null shows "—" (not available, never 0)
export const Ring = ({ value, size = 44, className, countDelay }) => (
  <span className={cn('relative inline-grid shrink-0 place-items-center', className)} style={{ width: size, height: size }}>
    <svg viewBox="0 0 36 36" className="absolute inset-0 -rotate-90">
      <circle cx="18" cy="18" r="15.5" fill="none" className="stroke-hc-fg/10" strokeWidth="2.5" />
      {value != null && (
        <circle cx="18" cy="18" r="15.5" fill="none" pathLength="100" strokeWidth="2.5"
          strokeDasharray="100" strokeDashoffset={100 - value} className="hc-ring stroke-hc-accent" />
      )}
    </svg>
    <span className={cn('font-semibold tabular-nums', size > 60 ? 'font-display text-2xl' : 'text-[0.72rem]', value == null && 'text-hc-muted')}
      data-count={countDelay != null ? value : undefined} data-count-delay={countDelay}>
      {value ?? '—'}
    </span>
  </span>
);

const Bar = ({ value, className }) => (
  <span className={cn('block h-1.5 w-full bg-hc-fg/10', className)}>
    <span className="hc-bar block h-full origin-left bg-hc-accent" style={{ transform: `scaleX(${value / 100})` }} />
  </span>
);

const STATE = {
  ok: { Icon: Check, cls: 'border-hc-accent/40 text-hc-accent' },
  flag: { Icon: Flag, cls: 'border-hc-warn/40 text-hc-warn' },
  na: { Icon: Minus, cls: 'border-hc-fg/15 text-hc-muted' },
};
const Chip = ({ state, icon: SourceIcon, children }) => {
  const { Icon, cls } = STATE[state];
  return (
    <span className={cn('inline-flex items-center gap-1 border px-1.5 py-0.5 text-[0.65rem] font-medium', cls)}>
      {SourceIcon && <SourceIcon className="h-3 w-3" />}{children}<Icon className="h-3 w-3" strokeWidth={2.5} />
    </span>
  );
};

/* ── Product moments ───────────────────────────────────────────────── */

const ROWS = [
  { name: 'Candidate A', role: 86, cred: 92, src: ['ok', 'ok', 'ok'], status: 'Interview' },
  { name: 'Candidate B', role: 74, cred: null, src: ['na', 'ok', 'na'], status: 'Screened' },
  { name: 'Candidate C', role: 61, cred: 48, src: ['flag', 'ok', 'na'], status: 'Screened' },
];
const SOURCES = [Github, Linkedin, Globe];

export const CandidateListMock = ({ className }) => (
  <Window title="Frontend Engineer · Pipeline" className={className}>
    <div className="grid grid-cols-[1fr_auto_auto] items-center gap-x-4 border-b border-hc-fg/10 pb-2 text-[0.6rem] font-medium uppercase tracking-[0.14em] text-hc-muted sm:gap-x-6">
      <span>Candidate</span><span>Role match</span><span>Credibility</span>
    </div>
    <ul>
      {ROWS.map(({ name, role, cred, src, status }, i) => (
        <li key={name} style={{ '--i': i }}
          className="hc-pop grid grid-cols-[1fr_auto_auto] items-center gap-x-4 border-b border-hc-fg/10 py-3 last:border-0 sm:gap-x-6">
          <div className="flex min-w-0 items-center gap-3">
            <span className="grid h-8 w-8 shrink-0 place-items-center bg-hc-fg text-xs font-semibold text-hc-bg">{name.slice(-1)}</span>
            <div className="min-w-0">
              <p className="truncate text-sm font-medium">{name} <span className="ml-1 text-[0.65rem] font-normal text-hc-muted">{status}</span></p>
              <div className="mt-1 flex flex-wrap gap-1">
                {src.map((s, j) => <Chip key={j} state={s} icon={SOURCES[j]} />)}
              </div>
            </div>
          </div>
          <Ring value={role} className="justify-self-center" />
          <Ring value={cred} className="justify-self-center" />
        </li>
      ))}
    </ul>
    <p className="mt-2 text-[0.65rem] text-hc-muted">— means not available, never 0.</p>
  </Window>
);

const CLAIMS = [
  { claim: '5 yrs React', state: 'ok', verdict: 'Verified on GitHub', note: 'React in commits since 2020 across 14 repos' },
  { claim: 'Led a team of 8', state: 'flag', verdict: 'Unverified', note: 'Not supported by LinkedIn or the web' },
  { claim: 'Shipped portfolio.example.com', state: 'ok', verdict: 'Project reviewed', note: 'Landing page and 2 inner pages visited' },
];

export const DossierMock = ({ className }) => (
  <Window title="Candidate A · Dossier" className={className}>
    <ul className="space-y-2.5">
      {CLAIMS.map(({ claim, state, verdict, note }, i) => (
        <li key={claim} style={{ '--i': i }} className="hc-pop border border-hc-fg/10 bg-hc-bg/50 p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-sm"><span className="text-hc-muted">Claim: </span><span className="font-medium">{claim}</span></p>
            <Chip state={state}>{verdict}</Chip>
          </div>
          <p className="mt-1 text-[0.7rem] text-hc-muted">{note}</p>
        </li>
      ))}
    </ul>
  </Window>
);

export const InterviewMock = ({ className }) => (
  <Window title="Interview kit · Candidate A" className={className}>
    <p className="text-[0.6rem] font-medium uppercase tracking-[0.14em] text-hc-accent">Tailored question · Technical</p>
    <p className="mt-2 font-display text-lg leading-snug md:text-xl">
      “Your resume says you moved a design system to TypeScript. What broke first, and how did you catch it?”
    </p>
    <ul className="mt-4 space-y-1.5 text-xs">
      {['Names a concrete failure', 'Explains how it was found', 'Owns the fix'].map((t, i) => (
        <li key={t} style={{ '--i': i + 1 }} className="hc-pop flex items-center gap-2">
          <span className={cn('grid h-4 w-4 place-items-center border', i < 2 ? 'border-hc-accent bg-hc-accent text-hc-bg' : 'border-hc-fg/30')}>
            {i < 2 && <Check className="h-3 w-3" strokeWidth={3} />}
          </span>
          {t}
        </li>
      ))}
    </ul>
    <div className="mt-4 flex items-center gap-2 border border-hc-fg/15 px-3 py-2 text-xs text-hc-muted">
      <Search className="h-3.5 w-3.5" /> Fact check: “Led a team of 8”
    </div>
  </Window>
);

/* ── How it works ──────────────────────────────────────────────────── */

export const UploadMock = () => (
  <Window title="Frontend Engineer · Upload">
    <div className="grid place-items-center border border-dashed border-hc-fg/25 py-6 text-xs text-hc-muted">
      <FileText className="mb-2 h-6 w-6 text-hc-accent" strokeWidth={1.5} />
      Drop PDF, DOCX or TXT resumes
    </div>
    <ul className="mt-4 space-y-3 text-xs">
      {[['candidate-a.pdf', 100, 'Parsed'], ['candidate-b.docx', 70, 'Parsing'], ['candidate-c.txt', 0, 'Queued']].map(([f, v, s], i) => (
        <li key={f} style={{ '--i': i }} className="hc-pop">
          <div className="mb-1.5 flex justify-between"><span className="font-medium">{f}</span><span className="text-hc-muted">{s}</span></div>
          <Bar value={v} />
        </li>
      ))}
    </ul>
  </Window>
);

export const SkillMatchMock = () => (
  <Window title="Candidate A · Role match">
    <div className="flex items-center gap-4">
      <Ring value={86} size={72} />
      <p className="text-xs text-hc-muted">Built skill by skill from what the resume shows, not from keywords.</p>
    </div>
    <ul className="mt-4 space-y-3 text-xs">
      {[['React', 92, 'Shown in work'], ['TypeScript', 84, 'Shown in work'], ['Testing', 58, 'Mentioned once'], ['GraphQL', null, 'Not shown']].map(([s, v, note], i) => (
        <li key={s} style={{ '--i': i }} className="hc-pop">
          <div className="mb-1.5 flex justify-between"><span className="font-medium">{s}</span><span className="text-hc-muted">{note}</span></div>
          {v == null ? <span className="block h-1.5 border border-dashed border-hc-fg/20" /> : <Bar value={v} />}
        </li>
      ))}
    </ul>
  </Window>
);

const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri'];
const BUSY = new Set([1, 2, 5, 8, 9, 12, 14, 17, 18]);
export const ScheduleMock = () => (
  <Window title="Schedule interview · Candidate A">
    <p className="text-xs text-hc-muted">Common free time across 3 connected calendars</p>
    <div className="mt-3 grid grid-cols-5 gap-1.5 text-center text-[0.65rem]">
      {DAYS.map((d) => <span key={d} className="pb-1 font-medium text-hc-muted">{d}</span>)}
      {Array.from({ length: 20 }, (_, i) => (
        <span key={i} style={{ '--i': i % 5 }}
          className={cn('hc-pop h-7 border',
            BUSY.has(i) ? 'border-transparent bg-[repeating-linear-gradient(135deg,rgb(var(--hc-fg)/0.08)_0_4px,transparent_4px_8px)]'
              : i === 13 ? 'border-hc-accent bg-hc-accent text-hc-bg' : 'border-hc-accent/40')}>
          {i === 13 && <Check className="mx-auto mt-1.5 h-3.5 w-3.5" strokeWidth={3} />}
        </span>
      ))}
    </div>
    <div className="mt-4 flex items-center gap-2 border border-hc-fg/15 px-3 py-2 text-xs">
      <Video className="h-3.5 w-3.5 text-hc-accent" /> Thu 14:00 · Meet link added
    </div>
  </Window>
);

export const ScorecardMock = () => (
  <Window title="Scorecard · Candidate A">
    <ul className="space-y-3 text-xs">
      {[['System design', 3], ['Communication', 4], ['Testing', 2]].map(([c, v], i) => (
        <li key={c} style={{ '--i': i }} className="hc-pop flex items-center justify-between gap-3">
          <span className="font-medium">{c}</span>
          <span className="flex gap-1">
            {[1, 2, 3, 4].map((n) => (
              <span key={n} className={cn('grid h-6 w-6 place-items-center border text-[0.65rem]',
                n === v ? 'border-hc-accent bg-hc-accent font-semibold text-hc-bg' : 'border-hc-fg/15 text-hc-muted')}>{n}</span>
            ))}
          </span>
        </li>
      ))}
    </ul>
    <div className="mt-4 flex items-start gap-2 border border-hc-fg/15 px-3 py-2 text-xs text-hc-muted">
      <MessageSquareText className="mt-0.5 h-3.5 w-3.5 shrink-0" />
      Other interviewers’ ratings stay hidden until you submit yours.
    </div>
  </Window>
);
