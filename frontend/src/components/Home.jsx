import React, { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { ArrowRight, CalendarClock, Globe, MessageSquareText, PenLine, Pause, Play } from 'lucide-react';
import { useAuth } from '../hooks/useAuth';
import { useReveal } from '../hooks/useReveal';
import HireCertLogo, { HireCertMark } from './brand/HireCertLogo';
import { Github, Linkedin } from './BrandIcons';
import { ThemeToggle } from './Sidebar';
import { cn } from '../lib/utils';
import {
  reducedMotion, useActiveSection, useActiveStep, useCountUp, usePageProgress, useParallax, useScrollProgress, useSpotlight,
} from './landing/motion';
import {
  CandidateListMock, DossierMock, InterviewMock, Ring, ScheduleMock, ScorecardMock, SkillMatchMock, UploadMock,
} from './landing/Mockups';
import heroLight from '../assets/landing/hero-light.webp';
import heroLight640 from '../assets/landing/hero-light-640.webp';
import heroDark from '../assets/landing/hero-dark.webp';
import heroDark640 from '../assets/landing/hero-dark-640.webp';

/*
 * Public landing page, branded HireCert ("certified hiring"). The signed-in app is
 * still called ResumeAI. Every claim below describes a feature that is on main;
 * the product mockups use fictional data. Colours come from the .hc-a / .hc-b
 * section tones in index.css, motion from landing/motion.js (off with reduced motion).
 */

const TITLE = 'HireCert · Certified hiring';

const NAV = [
  { href: '#inside', label: 'Product' },
  { href: '#how', label: 'How it works' },
  { href: '#features', label: 'Features' },
  { href: '#fairness', label: 'Fairness' },
];
const SECTION_IDS = NAV.map(({ href }) => href.slice(1));

const SIGNALS = [
  'GitHub repos checked',
  'LinkedIn history matched',
  'Web presence searched',
  'Skills proven in work, not keywords',
  'Missing scores shown as —',
];

// Real product facts only
const STATS = [
  { n: 3, label: 'Verification sources', text: 'GitHub, LinkedIn and the web' },
  { n: 5, label: 'Team roles', text: 'Owner to interviewer' },
  { n: 3, label: 'Resume formats', text: 'PDF, DOCX and TXT' },
  { n: 2, label: 'Calendar providers', text: 'Google and Microsoft' },
];

const STEPS = [
  { title: 'Upload', text: 'Drop a batch of PDF, DOCX or TXT resumes on a job. They are parsed in the background with live progress.', Mock: UploadMock },
  { title: 'Score on evidence', text: 'Each required skill is matched against what the resume actually shows, and the role match is built skill by skill.', Mock: SkillMatchMock },
  { title: 'Verify', text: "Claims are checked against the candidate's GitHub, LinkedIn and the web, and combined into one credibility score.", Mock: DossierMock },
  { title: 'Interview', text: 'Tailored questions, a fact checker for any claim, and scheduling against your team’s real calendars.', Mock: ScheduleMock },
  { title: 'Decide', text: 'Interviewers submit structured scorecards, and hiring reports show where every job and candidate stands.', Mock: ScorecardMock },
];

const PRINCIPLES = [
  { title: 'Evidence over keywords', text: 'A skill counts when the resume shows it in use, not when the word appears. Every score links back to the evidence behind it.' },
  { title: 'Missing is not zero', text: 'A score that can’t be computed shows as not available, never 0. When the AI service is down, HireCert says so instead of guessing.' },
  { title: 'Five roles, scoped access', text: 'Owner, admin, recruiter, hiring manager and interviewer. Hiring managers and interviewers see only the jobs they are assigned to.' },
  { title: 'Candidate data controls', text: 'Resume text reaches the AI as data, never as instructions. A candidate, their files and their history can be removed from a workspace in one step.' },
];

const MCP_TOOLS = ['list_jobs', 'get_job', 'list_candidates', 'search_candidates', 'get_candidate', 'pipeline_summary', 'update_candidate_status'];

const PROBLEM = 'Resumes are written to pass keyword filters. Skills get listed, not shown, and claims go unchecked until the interview. HireCert reads every resume against the job, checks it against outside *evidence, and shows you what each score rests on.';

/* ── Hooks ─────────────────────────────────────────────────────────────── */

// Page title and smooth anchor scrolling only while the landing page is open
const useLandingHead = () => {
  useEffect(() => {
    const previous = document.title;
    const root = document.documentElement;
    document.title = TITLE;
    if (!reducedMotion()) root.style.scrollBehavior = 'smooth';
    return () => { document.title = previous; root.style.scrollBehavior = ''; };
  }, []);
};

// Follows the app theme (a class on <html>), so only one hero image is fetched
const useDarkTheme = () => {
  const [dark, setDark] = useState(() => document.documentElement.classList.contains('dark'));
  useEffect(() => {
    const root = document.documentElement;
    const observer = new MutationObserver(() => setDark(root.classList.contains('dark')));
    observer.observe(root, { attributes: true, attributeFilter: ['class'] });
    return () => observer.disconnect();
  }, []);
  return dark;
};

/* ── Pieces ────────────────────────────────────────────────────────────── */

const btn = (solid) => cn(
  'hc-btn group inline-flex h-11 items-center justify-center gap-2 whitespace-nowrap border px-5 text-[0.72rem] font-medium uppercase tracking-[0.16em]',
  'motion-safe:active:translate-y-px [&_svg]:h-4 [&_svg]:w-4 [&_svg]:transition-transform motion-safe:hover:[&_svg]:translate-x-1',
  solid
    ? 'border-hc-fg bg-hc-fg text-hc-bg [--sweep:rgb(var(--hc-accent))] hover:border-hc-accent'
    : 'border-hc-fg/60 [--sweep:rgb(var(--hc-fg))] hover:border-hc-fg hover:text-hc-bg focus-visible:text-hc-bg',
);

const Label = ({ as: Tag = 'p', children, className, ...props }) => (
  <Tag className={cn('text-[0.7rem] font-medium uppercase tracking-[0.18em] text-hc-muted', className)} {...props}>{children}</Tag>
);

// Full-width section with the newspaper column frame
const Frame = ({ className, children }) => (
  <div className={cn('mx-auto max-w-[1440px] border-hc-fg/15 md:border-x', className)}>{children}</div>
);

// Section title that rises out of a mask when it scrolls into view
const SectionHead = ({ id, label, children, className }) => {
  const ref = useReveal();
  return (
    <div ref={ref} className={cn('flex flex-wrap items-end justify-between gap-4 px-4 pb-10 pt-20 md:px-8 md:pt-28', className)}>
      <h2 id={id} className="max-w-5xl font-display text-[clamp(2.6rem,6.5vw,6rem)] uppercase leading-[0.9] tracking-[-0.02em]">
        <span className="hc-mask"><span>{children}</span></span>
      </h2>
      <Label style={{ '--i': 1 }}>{label}</Label>
    </div>
  );
};

const AuthActions = ({ user, loading, size = 'sm' }) => {
  if (loading) return null; // so signed-in users don't see "Sign in" flash
  if (user) return <Link to="/dashboard" className={btn(true)}>Open dashboard <ArrowRight aria-hidden="true" /></Link>;
  return size === 'sm' ? (
    <>
      <Link to="/login" className={cn(btn(false), 'hidden md:inline-flex')}>Sign in</Link>
      <Link to="/register" className={btn(true)}>Get started</Link>
    </>
  ) : (
    <>
      <Link to="/register" className={btn(true)}>Get started <ArrowRight aria-hidden="true" /></Link>
      <Link to="/login" className={btn(false)}>Sign in</Link>
    </>
  );
};

const Header = ({ user, loading }) => {
  const progressRef = usePageProgress();
  const active = useActiveSection(SECTION_IDS);
  const closeMenu = (e) => e.currentTarget.closest('details')?.removeAttribute('open');
  const current = (href) => (active === href.slice(1) ? 'location' : undefined);
  return (
    <header className="sticky top-0 z-40 border-b border-hc-fg/15 bg-hc-bg/90 backdrop-blur supports-[backdrop-filter]:bg-hc-bg/75">
      <Frame className="grid h-16 grid-cols-[1fr_auto_1fr] items-center gap-3 px-4 md:px-8">
        <nav aria-label="Page sections" className="flex items-center">
          <details className="relative lg:hidden">
            <summary className="flex h-10 cursor-pointer list-none items-center border border-hc-fg/60 px-3 text-[0.72rem] font-medium uppercase tracking-[0.16em] hover:bg-hc-fg hover:text-hc-bg [&::-webkit-details-marker]:hidden">
              Menu
            </summary>
            <ul className="absolute left-0 top-12 w-56 border border-hc-fg/20 bg-hc-bg py-2 shadow-pop">
              {NAV.map(({ href, label }) => (
                <li key={href}>
                  <a href={href} onClick={closeMenu} aria-current={current(href)}
                    className="block px-4 py-2.5 text-sm hover:bg-hc-fg/5 aria-[current=location]:text-hc-accent">{label}</a>
                </li>
              ))}
            </ul>
          </details>
          <ul className="hidden items-center gap-7 lg:flex">
            {NAV.map(({ href, label }) => (
              <li key={href}>
                <a href={href} aria-current={current(href)}
                  className="relative py-1 text-[0.72rem] font-medium uppercase tracking-[0.16em] text-hc-muted after:absolute after:inset-x-0 after:bottom-0 after:h-px after:origin-left after:scale-x-0 after:bg-hc-accent after:transition-transform after:duration-300 hover:text-hc-fg aria-[current=location]:text-hc-fg aria-[current=location]:after:scale-x-100">
                  {label}
                </a>
              </li>
            ))}
          </ul>
        </nav>
        <Link to="/" aria-label="HireCert home" className="justify-self-center">
          <HireCertLogo markClassName="h-7 w-7" />
        </Link>
        <div className="flex items-center justify-end gap-2">
          <ThemeToggle />
          {/* On phones the hero's buttons sit right below, so the bar keeps only the logo */}
          <div className="hidden gap-2 sm:flex"><AuthActions user={user} loading={loading} /></div>
        </div>
      </Frame>
      <div ref={progressRef} aria-hidden="true" className="absolute inset-x-0 -bottom-px h-[2px] origin-left bg-hc-accent" style={{ transform: 'scaleX(0)' }} />
    </header>
  );
};

const Hero = ({ user, loading, dark }) => {
  const parallaxRef = useParallax();
  return (
    <section aria-labelledby="hero-title" className="hc-a hc-grain">
      <Frame className="flex min-h-[calc(100svh-4rem-3.5rem)] flex-col">
        <div className="grid grid-cols-2 border-b border-hc-fg/15 md:grid-cols-3">
          <Label className="px-4 py-3 md:px-8">Certified hiring</Label>
          <Label className="hidden border-l border-hc-fg/15 px-8 py-3 md:block">Evidence-based resume screening</Label>
          <Label className="border-l border-hc-fg/15 px-4 py-3 text-right md:px-8">Open source</Label>
        </div>

        <div className="grid flex-1 lg:grid-cols-12">
          <div className="flex flex-col justify-between gap-10 px-4 pb-10 pt-10 md:px-8 lg:col-span-7 lg:pb-12 lg:pt-14">
            <h1 id="hero-title" className="font-display text-[clamp(3rem,14vw,9rem)] font-normal uppercase leading-[0.88] tracking-[-0.025em] lg:text-[min(8vw,7.5rem)]">
              <span className="hc-mask"><span style={{ '--i': 0 }}>Hire on</span></span>
              <span className="hc-mask"><span style={{ '--i': 1 }} className="italic text-hc-accent">evidence.</span></span>
            </h1>
            <div className="grid gap-8 xl:grid-cols-2 xl:items-end">
              <p style={{ '--i': 3 }} className="animate-fade-up max-w-md text-lg leading-relaxed md:text-xl">
                Resume screening that shows its working. Every candidate is scored skill by skill against your job,
                and their claims are checked against GitHub, LinkedIn and the web.
              </p>
              <div style={{ '--i': 4 }} className="animate-fade-up flex min-h-11 flex-wrap gap-3 xl:justify-end">
                <AuthActions user={user} loading={loading} size="lg" />
              </div>
            </div>
          </div>

          <figure ref={parallaxRef}
            className="relative flex items-center justify-center overflow-hidden border-t border-hc-fg/15 px-4 py-8 md:px-8 lg:col-span-5 lg:border-l lg:border-t-0 lg:px-6">
            <div className="hc-par-y relative w-full max-w-[600px]" style={{ '--s': 0.06 }}>
              <div className="hc-par" style={{ '--d': -10 }}>
                <div className="hc-img-in relative">
                  <img
                    src={dark ? heroDark : heroLight}
                    srcSet={dark ? `${heroDark640} 640w, ${heroDark} 1200w` : `${heroLight640} 640w, ${heroLight} 1200w`}
                    sizes="(min-width: 1440px) 560px, (min-width: 1024px) 40vw, 100vw"
                    width="1200" height="1160" fetchPriority="high" decoding="async"
                    alt="Illustration: a resume under an AI magnifying glass, linked to a network icon and a code icon, beside a green shield with a check mark labelled Verified trust score."
                    className="hc-hero-img block h-auto w-full"
                  />
                  <span aria-hidden="true" className="hc-glow absolute left-[60%] top-[8%] aspect-square w-[34%]" />
                  <span aria-hidden="true" className="hc-scan absolute left-[12%] top-[32%] h-[48%] w-[66%]" />
                </div>
              </div>
              {/* Live trust-score chip (example data) */}
              <div aria-hidden="true" className="hc-par absolute bottom-[3%] left-0" style={{ '--d': 18 }}>
                <div className="hc-chip-in hc-now flex items-center gap-3 border border-hc-fg/15 bg-hc-card/90 py-2.5 pl-2.5 pr-4 shadow-[0_20px_40px_-20px_rgb(0_0_0/0.4)] backdrop-blur">
                  <Ring value={92} size={46} countDelay={500} />
                  <span>
                    <span className="block text-[0.6rem] font-medium uppercase tracking-[0.16em] text-hc-muted">Trust score</span>
                    <span className="mt-0.5 flex items-center gap-1.5 text-sm font-medium">
                      <HireCertMark className="h-4 w-4" /> Candidate A · verified
                    </span>
                  </span>
                </div>
              </div>
            </div>
          </figure>
        </div>
      </Frame>
    </section>
  );
};

// Slow strip of what gets checked; the button pauses every looping animation on the page
const Marquee = ({ paused, onToggle }) => {
  const items = (hidden) => (
    <ul className={cn('flex shrink-0', hidden && 'hc-marquee-dup')} aria-hidden={hidden || undefined} aria-label={hidden ? undefined : 'What HireCert checks'}>
      {SIGNALS.map((s) => (
        <li key={s} className="flex items-center gap-5 whitespace-nowrap px-5 font-display text-lg uppercase tracking-[0.02em] md:text-xl">
          <HireCertMark variant="mono" className="h-4 w-4 text-hc-accent" />{s}
        </li>
      ))}
    </ul>
  );
  return (
    <div className="hc-b flex h-14 items-stretch border-b border-hc-fg/15 motion-reduce:h-auto motion-reduce:py-3">
      <div className="flex min-w-0 flex-1 items-center overflow-hidden">
        <div className="hc-marquee">{items(false)}{items(true)}</div>
      </div>
      <button type="button" onClick={onToggle} aria-pressed={paused}
        className="flex shrink-0 items-center gap-2 border-l border-hc-fg/15 px-4 text-[0.65rem] font-medium uppercase tracking-[0.16em] text-hc-muted hover:text-hc-fg motion-reduce:hidden">
        {paused ? <Play className="h-3.5 w-3.5" aria-hidden="true" /> : <Pause className="h-3.5 w-3.5" aria-hidden="true" />}
        <span className="hidden sm:inline">{paused ? 'Play' : 'Pause'} motion</span>
        <span className="sr-only sm:hidden">Pause motion</span>
      </button>
    </div>
  );
};

const Problem = () => {
  const readRef = useScrollProgress();
  const statsRef = useReveal();
  const words = PROBLEM.split(' ');
  return (
    <section aria-labelledby="problem" className="hc-b">
      <Frame className="grid lg:grid-cols-12">
        <div className="border-b border-hc-fg/15 px-4 py-6 md:px-8 lg:col-span-3 lg:border-b-0 lg:border-r lg:py-24">
          <Label as="h2" id="problem">01 · The problem</Label>
        </div>
        <p ref={readRef} style={{ '--n': words.length + 2 }}
          className="hc-words px-4 py-16 font-display text-[clamp(1.6rem,3.7vw,3.5rem)] uppercase leading-[1.08] tracking-[-0.01em] md:px-8 lg:col-span-9 lg:py-24">
          {words.map((w, i) => (
            <span key={i} style={{ '--i': i }} className={w.startsWith('*') ? 'italic text-hc-accent' : undefined}>
              {w.replace(/^\*/, '')}{' '}
            </span>
          ))}
        </p>
      </Frame>
      <Frame className="border-t border-hc-fg/15">
        <ul ref={statsRef} className="hc-stagger grid grid-cols-2 lg:grid-cols-4" aria-label="Product facts">
          {STATS.map(({ n, label, text }, i) => (
            <li key={label} style={{ '--i': i }}
              className={cn('border-hc-fg/15 px-4 py-10 md:px-8', i % 2 && 'border-l', i > 1 && 'border-t lg:border-t-0', i === 2 && 'lg:border-l')}>
              <p className="font-display text-[clamp(3.5rem,7vw,6.5rem)] leading-none tabular-nums" data-count={n}>{n}</p>
              <p className="mt-4 text-sm font-medium">{label}</p>
              <p className="mt-1 text-sm text-hc-muted">{text}</p>
            </li>
          ))}
        </ul>
      </Frame>
    </section>
  );
};

const Caption = ({ n, children }) => (
  <figcaption className="mt-4 flex gap-4 text-xs leading-relaxed text-hc-muted">
    <span className="shrink-0 font-medium text-hc-fg">Fig. {n}</span><span>{children}</span>
  </figcaption>
);

const Inside = () => {
  const ref = useReveal();
  return (
    <section id="inside" aria-labelledby="inside-title" className="hc-a hc-grain scroll-mt-16">
      <Frame>
        <SectionHead id="inside-title" label="02 · Inside HireCert">
          The evidence, <span className="italic text-hc-accent">on screen</span>
        </SectionHead>
        <div ref={ref} className="hc-stagger grid gap-10 border-t border-hc-fg/15 px-4 py-12 md:px-8 lg:grid-cols-12 lg:gap-8 lg:py-20">
          <figure style={{ '--i': 0 }} className="lg:sticky lg:top-24 lg:col-span-7 lg:row-span-2 lg:self-start">
            <CandidateListMock />
            <Caption n="02">Role match and credibility side by side for every candidate, with what each source found. A dash means a score is not available.</Caption>
          </figure>
          <figure style={{ '--i': 1 }} className="lg:col-span-5">
            <DossierMock />
            <Caption n="03">Each claim in the dossier is marked verified, reviewed or unverified, with the evidence behind it.</Caption>
          </figure>
          <figure style={{ '--i': 2 }} className="lg:col-span-5">
            <InterviewMock />
            <Caption n="04">Interview questions written for this resume and this job, with what to listen for and a fact checker.</Caption>
          </figure>
        </div>
      </Frame>
    </section>
  );
};

// Sticky step list on the left, matching mockup on the right (stacked on small screens)
const How = () => {
  const [triggersRef, active] = useActiveStep();
  return (
    <section id="how" aria-labelledby="how-title" className="hc-b scroll-mt-16">
      <Frame>
        <SectionHead id="how-title" label="03 · Five steps">How it works</SectionHead>
        <div className="border-t border-hc-fg/15 lg:grid lg:grid-cols-12">
          <div className="lg:col-span-5 lg:border-r lg:border-hc-fg/15">
            <ol className="lg:sticky lg:top-16 lg:flex lg:h-[calc(100svh-4rem)] lg:flex-col lg:justify-center lg:gap-1">
              {STEPS.map(({ title, text, Mock }, i) => (
                <li key={title} className={cn('relative border-b border-hc-fg/15 px-4 py-10 last:border-0 md:px-8 lg:border-0 lg:py-4',
                  'lg:transition-colors lg:duration-500', i !== active && 'lg:text-hc-muted')}>
                  <span aria-hidden="true" className={cn('absolute inset-y-2 left-0 hidden w-[2px] origin-top bg-hc-accent transition-transform duration-500 lg:block',
                    i === active ? 'scale-y-100' : 'scale-y-0')} />
                  <div className="flex gap-5">
                    <span className="pt-1 font-display text-sm italic text-hc-accent" aria-hidden="true">{String(i + 1).padStart(2, '0')}</span>
                    <div>
                      <h3 className="font-display text-2xl uppercase leading-tight xl:text-3xl">{title}</h3>
                      <p className="mt-2 max-w-md text-sm leading-relaxed text-hc-muted">{text}</p>
                    </div>
                  </div>
                  <div className="mt-8 lg:hidden"><Mock /></div>
                </li>
              ))}
            </ol>
          </div>
          <div className="relative hidden lg:col-span-7 lg:block">
            <div className="sticky top-16 flex h-[calc(100svh-4rem)] items-center justify-center px-12">
              <div className="hc-stage grid w-full max-w-lg">
                {STEPS.map(({ title, Mock }, i) => (
                  <div key={title} data-active={i === active ? '' : undefined}><Mock /></div>
                ))}
              </div>
            </div>
            <div ref={triggersRef} aria-hidden="true" className="-mt-[calc(100svh-4rem)]">
              {STEPS.map(({ title }, i) => <div key={title} data-step={i} className="h-[60svh]" />)}
            </div>
          </div>
        </div>
      </Frame>
    </section>
  );
};

const Card = ({ i, dark, icon: Icon, title, text, className, children }) => (
  <li style={{ '--i': i }} data-spot={dark ? '' : undefined}
    className={cn('hc-card flex flex-col border border-hc-fg/15 bg-hc-card p-6 md:p-7', dark && 'hc-b border-transparent', className)}>
    <span className="hc-edge" aria-hidden="true" />
    {dark && <span className="hc-spot" aria-hidden="true" />}
    {children}
    <div className={cn(children && 'mt-auto pt-8')}>
      {Icon && <span className="mb-10 grid h-10 w-10 place-items-center border border-hc-fg/15 text-hc-accent"><Icon className="h-5 w-5" strokeWidth={1.5} aria-hidden="true" /></span>}
      <h3 className="font-display text-2xl uppercase leading-tight">{title}</h3>
      <p className="mt-2 max-w-xl text-sm leading-relaxed text-hc-muted">{text}</p>
    </div>
  </li>
);

const Features = () => {
  const revealRef = useReveal();
  const spotRef = useSpotlight();
  return (
    <section id="features" aria-labelledby="features-title" className="hc-a hc-grain scroll-mt-16">
      <Frame>
        <SectionHead id="features-title" label="04 · Features">What you get</SectionHead>
        <div ref={spotRef} className="border-t border-hc-fg/15 px-4 py-10 md:px-8 lg:py-16">
          <ul ref={revealRef} className="hc-stagger grid gap-4 md:grid-cols-2 lg:grid-cols-4">
            <Card i={0} dark className="md:col-span-2 lg:row-span-2" title="Credibility checks"
              text="A GitHub authenticity pipeline, LinkedIn employment and education matching, and a web check, combined into one credibility score next to the role match.">
              <div aria-hidden="true" className="flex flex-wrap items-center gap-6">
                <ul className="min-w-[12rem] flex-1 space-y-2">
                  {[[Github, 'GitHub', 'Authentic'], [Linkedin, 'LinkedIn', 'Matched'], [Globe, 'Web', 'Found']].map(([Icon, name, state], j) => (
                    <li key={name} style={{ '--i': j }} className="hc-pop flex items-center justify-between border border-hc-fg/10 px-3 py-2.5 text-xs">
                      <span className="flex items-center gap-2"><Icon className="h-3.5 w-3.5" />{name}</span>
                      <span className="text-hc-accent">{state}</span>
                    </li>
                  ))}
                </ul>
                <Ring value={92} size={104} />
              </div>
            </Card>
            <Card i={1} className="md:col-span-2" title="Evidence, not extra points"
              text="Coding profiles, portfolios and on-demand AI reviews of deployed projects are shown in the dossier with any overstated claims flagged. They never change a score.">
              <div aria-hidden="true" className="flex flex-wrap gap-2 text-xs">
                {['Portfolio', 'Kaggle', 'Stack Overflow', 'Project review'].map((t, j) => (
                  <span key={t} style={{ '--i': j }} className="hc-pop border border-hc-fg/15 px-2.5 py-1">{t}</span>
                ))}
                <span style={{ '--i': 4 }} className="hc-pop border border-hc-accent/40 px-2.5 py-1 text-hc-accent">Score unchanged</span>
              </div>
            </Card>
            <Card i={2} icon={MessageSquareText} title="Interview kit"
              text="Questions tailored to the job and the resume, a checklist to score answers, and a fact checker you can ask about any claim." />
            <Card i={3} title="Scorecards"
              text="Rate each competency 1 to 4 against written anchors, with evidence. Interviewers see only their own card until they submit.">
              <div aria-hidden="true" className="flex gap-1.5">
                {[1, 2, 3, 4].map((n) => (
                  <span key={n} className={cn('grid h-10 w-10 place-items-center border font-display text-lg',
                    n === 3 ? 'border-hc-accent bg-hc-accent text-hc-bg' : 'border-hc-fg/15 text-hc-muted')}>{n}</span>
                ))}
              </div>
            </Card>
            <Card i={4} className="md:col-span-2" title="Hiring reports"
              text="Funnel, time in stage, stuck candidates and job health, with CSV export.">
              <ul aria-hidden="true" className="space-y-2 text-xs">
                {[['Applied', 100], ['Screened', 64], ['Interview', 30], ['Offer', 12]].map(([stage, v]) => (
                  <li key={stage} className="grid grid-cols-[5.5rem_1fr] items-center gap-3">
                    <span className="text-hc-muted">{stage}</span>
                    <span className="h-3 bg-hc-fg/5"><span className="hc-bar block h-full bg-hc-accent/80" style={{ transform: `scaleX(${v / 100})` }} /></span>
                  </li>
                ))}
              </ul>
            </Card>
            <Card i={5} icon={CalendarClock} title="Scheduling"
              text="Connect Google or Microsoft calendars, find common free time, book with a Meet or Teams link or send a self-scheduling link. Optional Slack posts." />
            <Card i={6} icon={PenLine} title="Job descriptions & cover letters"
              text="Draft a job description from the title, level and skills, with notes on wording that may put people off. Cover letters are paired with their resume." />
            <Card i={7} dark className="md:col-span-2 lg:col-span-4" title="API & MCP"
              text="Workspace API keys and an MCP server, so AI assistants can list jobs, read candidates and move them through the pipeline.">
              <pre aria-hidden="true" className="overflow-x-auto border border-hc-fg/10 bg-hc-bg/60 p-4 font-mono text-xs leading-relaxed">
                <span className="text-hc-muted">POST /mcp · tools/list</span>{'\n'}
                {MCP_TOOLS.map((t, j) => <span key={t}><span className="text-hc-accent">→</span> {t}{j % 4 === 3 ? '\n' : '   '}</span>)}
              </pre>
            </Card>
          </ul>
        </div>
      </Frame>
    </section>
  );
};

const Fairness = () => {
  const wipeRef = useScrollProgress(0.9, 0.5);
  const principlesRef = useReveal();
  return (
    <section id="fairness" aria-labelledby="fairness-title" className="hc-b relative scroll-mt-16 overflow-hidden">
      <img src={heroDark} srcSet={`${heroDark640} 640w, ${heroDark} 1200w`} sizes="(min-width: 1024px) 70vw, 100vw"
        alt="" width="1200" height="1160" loading="lazy" decoding="async"
        className="hc-fade-img pointer-events-none absolute right-0 top-0 h-[26rem] w-full object-cover object-right-top opacity-30 md:h-[44rem] md:opacity-50 lg:w-[70%]" />
      <Frame className="relative">
        <SectionHead id="fairness-title" label="05 · Trust" className="lg:pb-16">
          Fair by <span className="italic text-hc-accent">design</span>
        </SectionHead>
      </Frame>
      <div ref={wipeRef} aria-hidden="true"
        className="relative select-none overflow-hidden whitespace-nowrap border-y border-hc-fg/15 text-center font-display text-[clamp(3.5rem,14.5vw,15rem)] uppercase leading-[1.05] tracking-[-0.03em]">
        <p className="hc-outline">Certified</p>
        <div className="hc-wipe absolute inset-0"><p className="text-hc-accent">Certified</p></div>
      </div>
      <Frame className="relative">
        <ul ref={principlesRef} className="hc-stagger grid md:grid-cols-2">
          {PRINCIPLES.map(({ title, text }, i) => (
            <li key={title} style={{ '--i': i }}
              className="flex gap-6 border-b border-hc-fg/15 px-4 py-12 md:px-8 md:[&:nth-child(even)]:border-l md:[&:nth-last-child(-n+2)]:border-b-0">
              <span aria-hidden="true" className="hc-mask shrink-0 font-display text-[clamp(2.75rem,5vw,4.5rem)] italic leading-none text-hc-accent">
                <span style={{ '--i': i }}>{String(i + 1).padStart(2, '0')}</span>
              </span>
              <div>
                <h3 className="font-display text-2xl uppercase leading-tight md:text-3xl">{title}</h3>
                <p className="mt-3 max-w-md text-sm leading-relaxed text-hc-muted md:text-base">{text}</p>
              </div>
            </li>
          ))}
        </ul>
      </Frame>
    </section>
  );
};

/* ── Page ──────────────────────────────────────────────────────────────── */

const Home = () => {
  const { user, loading } = useAuth();
  const dark = useDarkTheme();
  const countRef = useCountUp();
  const wordmarkRef = useReveal();
  const [paused, setPaused] = useState(false);
  useLandingHead();

  return (
    <div ref={countRef} className={cn('hc-a min-h-[100dvh] overflow-x-clip font-sans', paused && 'hc-paused')}>
      <a href="#main" className="sr-only z-50 bg-hc-fg px-4 py-2 text-sm text-hc-bg focus:not-sr-only focus:fixed focus:left-3 focus:top-3">
        Skip to content
      </a>

      <Header user={user} loading={loading} />

      <main id="main" tabIndex={-1} className="outline-none">
        <Hero user={user} loading={loading} dark={dark} />
        <Marquee paused={paused} onToggle={() => setPaused((p) => !p)} />
        <Problem />
        <Inside />
        <How />
        <Features />
        <Fairness />

        {/* Final call to action */}
        <section aria-labelledby="cta-title" className="hc-a hc-grain">
          <Frame className="px-4 py-24 text-center md:px-8 md:py-36">
            <HireCertMark className="mx-auto mb-8 h-12 w-12" />
            <h2 id="cta-title" className="mx-auto max-w-5xl font-display text-[clamp(2.6rem,7.5vw,7rem)] uppercase leading-[0.9] tracking-[-0.02em]">
              Start hiring on <span className="italic text-hc-accent">evidence</span>
            </h2>
            <p className="mx-auto mt-6 max-w-md text-hc-muted">Create a job, drop in your resumes and see the evidence behind every score.</p>
            <div className="mt-10 flex min-h-11 flex-wrap justify-center gap-3">
              <AuthActions user={user} loading={loading} size="lg" />
            </div>
          </Frame>
        </section>
      </main>

      <footer className="hc-b overflow-hidden">
        <Frame className="grid gap-8 px-4 pt-14 md:grid-cols-3 md:items-end md:px-8">
          <div>
            <HireCertLogo variant="mono" markClassName="h-7 w-7" />
            <p className="mt-3 text-sm text-hc-muted">Certified hiring. Formerly ResumeAI.</p>
          </div>
          <nav aria-label="Footer">
            <ul className="flex flex-wrap gap-x-6 gap-y-2 text-sm md:justify-center">
              {NAV.map(({ href, label }) => <li key={href}><a href={href} className="hover:underline">{label}</a></li>)}
            </ul>
          </nav>
          <a href="https://github.com/Inward17/ResumeAI" target="_blank" rel="noreferrer"
            className="inline-flex items-center gap-2 text-sm text-hc-link underline-offset-4 hover:underline md:justify-self-end">
            <Github className="h-4 w-4" aria-hidden="true" /> Source on GitHub
          </a>
        </Frame>
        <Frame>
          <p ref={wordmarkRef} aria-hidden="true"
            className="select-none px-2 pb-6 pt-10 text-center font-display text-[clamp(4rem,21vw,19rem)] font-medium leading-[0.8] tracking-[-0.04em]">
            <span className="hc-mask pb-[0.12em]"><span>HireCert</span></span>
          </p>
        </Frame>
      </footer>
    </div>
  );
};

export default Home;
