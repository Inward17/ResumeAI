import React, { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { ArrowRight, ArrowUpRight } from 'lucide-react';
import { useAuth } from '../hooks/useAuth';
import { useReveal } from '../hooks/useReveal';
import HireCertLogo from './brand/HireCertLogo';
import { Github } from './BrandIcons';
import { ThemeToggle } from './Sidebar';
import { cn } from '../lib/utils';
import heroLight from '../assets/landing/hero-light.webp';
import heroLight640 from '../assets/landing/hero-light-640.webp';
import heroDark from '../assets/landing/hero-dark.webp';
import heroDark640 from '../assets/landing/hero-dark-640.webp';

/*
 * Public landing page, branded HireCert ("certified hiring"). The signed-in app is
 * still called ResumeAI. Every claim below describes a feature that is on main.
 * Colours come from the .hc-a / .hc-b section tones in index.css.
 */

const TITLE = 'HireCert · Certified hiring';
const DISPLAY_FONT = 'https://fonts.googleapis.com/css2?family=Playfair+Display:ital,wght@0,400..700;1,400..700&display=swap';

const NAV = [
  { href: '#how', label: 'How it works' },
  { href: '#features', label: 'Features' },
  { href: '#fairness', label: 'Fairness' },
];

// Real product facts only
const STATS = [
  { n: '3', label: 'Verification sources', text: 'GitHub, LinkedIn and the web' },
  { n: '5', label: 'Team roles', text: 'Owner to interviewer' },
  { n: '3', label: 'Resume formats', text: 'PDF, DOCX and TXT' },
  { n: '2', label: 'Calendar providers', text: 'Google and Microsoft' },
];

const STEPS = [
  { title: 'Upload', text: 'Drop a batch of PDF, DOCX or TXT resumes on a job. They are parsed in the background with live progress.' },
  { title: 'Score on evidence', text: 'Each required skill is matched against what the resume actually shows, and the role match is built skill by skill.' },
  { title: 'Verify', text: "Claims are checked against the candidate's GitHub, LinkedIn and the web, and combined into one credibility score." },
  { title: 'Interview', text: 'Tailored questions, a fact checker for any claim, and scheduling against your team’s real calendars.' },
  { title: 'Decide', text: 'Interviewers submit structured scorecards, and hiring reports show where every job and candidate stands.' },
];

const FEATURES = [
  { title: 'Credibility checks', text: 'A GitHub authenticity pipeline, LinkedIn employment and education matching, and a web check, combined into one credibility score next to the role match.' },
  { title: 'Evidence, not extra points', text: 'Coding profiles, portfolios and on-demand AI reviews of deployed projects are shown in the dossier with any overstated claims flagged. They never change a score.' },
  { title: 'Interview kit', text: 'Questions tailored to the job and the resume, a checklist to score answers, and a fact checker you can ask about any claim.' },
  { title: 'Scorecards', text: 'Rate each competency 1 to 4 against written anchors, with evidence. Interviewers see only their own card until they submit, so others’ ratings can’t anchor theirs.' },
  { title: 'Hiring reports', text: 'Funnel, time in stage, stuck candidates and job health, with CSV export.' },
  { title: 'Scheduling', text: 'Connect Google or Microsoft calendars, find common free time, book with a Meet or Teams link or send a self-scheduling link. Optional Slack posts.' },
  { title: 'Job descriptions & cover letters', text: 'Draft a job description from the title, level and skills, with notes on wording that may put people off. Cover letters are paired with their resume and compared to it.' },
  { title: 'API & MCP', text: 'Workspace API keys and an MCP server, so AI assistants can list jobs, read candidates and move them through the pipeline.' },
];

const PRINCIPLES = [
  { title: 'Evidence over keywords', text: 'A skill counts when the resume shows it in use, not when the word appears. Every score links back to the evidence behind it.' },
  { title: 'Missing is not zero', text: 'A score that can’t be computed shows as not available, never 0. When the AI service is down, HireCert says so instead of guessing.' },
  { title: 'Five roles, scoped access', text: 'Owner, admin, recruiter, hiring manager and interviewer. Hiring managers and interviewers see only the jobs they are assigned to.' },
  { title: 'Candidate data controls', text: 'Resume text reaches the AI as data, never as instructions. A candidate, their files and their history can be removed from a workspace in one step.' },
];

const PROBLEM = 'Resumes are written to pass keyword filters. Skills get listed, not shown, and claims go unchecked until the interview. HireCert reads every resume against the job, checks it against outside *evidence, and shows you what each score rests on.';

/* ── Hooks ─────────────────────────────────────────────────────────────── */

// Page title and display font only while the landing page is open
const useLandingHead = () => {
  useEffect(() => {
    const previous = document.title;
    document.title = TITLE;
    if (!document.getElementById('hc-display-font')) {
      const link = Object.assign(document.createElement('link'), { id: 'hc-display-font', rel: 'stylesheet', href: DISPLAY_FONT });
      document.head.appendChild(link);
    }
    return () => { document.title = previous; };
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

// Sets --p from 0 to 1 as the element scrolls through the viewport (see .hc-words in index.css)
const useScrollProgress = () => {
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    if (!el || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return undefined;
    let frame = 0;
    const update = () => {
      frame = 0;
      const { top, height } = el.getBoundingClientRect();
      const vh = window.innerHeight;
      const p = (vh * 0.85 - top) / (height + vh * 0.35);
      el.style.setProperty('--p', Math.min(1, Math.max(0, p)).toFixed(3));
    };
    const onScroll = () => { if (!frame) frame = requestAnimationFrame(update); };
    update();
    window.addEventListener('scroll', onScroll, { passive: true });
    window.addEventListener('resize', onScroll);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener('scroll', onScroll);
      window.removeEventListener('resize', onScroll);
    };
  }, []);
  return ref;
};

/* ── Pieces ────────────────────────────────────────────────────────────── */

const btn = (solid) => cn(
  'inline-flex h-11 items-center justify-center gap-2 whitespace-nowrap border px-5 text-[0.72rem] font-medium uppercase tracking-[0.16em]',
  'motion-safe:active:translate-y-px [&_svg]:h-4 [&_svg]:w-4',
  solid
    ? 'border-hc-fg bg-hc-fg text-hc-bg hover:border-hc-accent hover:bg-hc-accent'
    : 'border-hc-fg/60 hover:border-hc-fg hover:bg-hc-fg hover:text-hc-bg',
);

const Label = ({ as: Tag = 'p', children, className, ...props }) => (
  <Tag className={cn('text-[0.7rem] font-medium uppercase tracking-[0.18em] text-hc-muted', className)} {...props}>{children}</Tag>
);

// Full-width section with the newspaper column frame
const Frame = ({ className, children }) => (
  <div className={cn('mx-auto max-w-[1440px] border-hc-fg/15 md:border-x', className)}>{children}</div>
);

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

/* ── Page ──────────────────────────────────────────────────────────────── */

const Home = () => {
  const { user, loading } = useAuth();
  const dark = useDarkTheme();
  const readRef = useScrollProgress();
  const statsRef = useReveal();
  const stepsRef = useReveal();
  const principlesRef = useReveal();
  useLandingHead();

  const words = PROBLEM.split(' ');
  const closeMenu = (e) => e.currentTarget.closest('details')?.removeAttribute('open');

  return (
    <div className="hc-a min-h-[100dvh] overflow-x-clip font-sans">
      <a href="#main" className="sr-only z-50 bg-hc-fg px-4 py-2 text-sm text-hc-bg focus:not-sr-only focus:fixed focus:left-3 focus:top-3">
        Skip to content
      </a>

      {/* Top bar: menu left, logo centred, account right */}
      <header className="sticky top-0 z-40 border-b border-hc-fg/15 bg-hc-bg/90 backdrop-blur supports-[backdrop-filter]:bg-hc-bg/80">
        <Frame className="grid h-16 grid-cols-[1fr_auto_1fr] items-center gap-3 px-4 md:px-8">
          <nav aria-label="Page sections" className="flex items-center">
            <details className="relative lg:hidden">
              <summary className="flex h-10 cursor-pointer list-none items-center border border-hc-fg/60 px-3 text-[0.72rem] font-medium uppercase tracking-[0.16em] hover:bg-hc-fg hover:text-hc-bg [&::-webkit-details-marker]:hidden">
                Menu
              </summary>
              <ul className="absolute left-0 top-12 w-56 border border-hc-fg/20 bg-hc-bg py-2 shadow-pop">
                {NAV.map(({ href, label }) => (
                  <li key={href}><a href={href} onClick={closeMenu} className="block px-4 py-2.5 text-sm hover:bg-hc-fg/5">{label}</a></li>
                ))}
              </ul>
            </details>
            <ul className="hidden items-center gap-7 lg:flex">
              {NAV.map(({ href, label }) => (
                <li key={href}>
                  <a href={href} className="text-[0.72rem] font-medium uppercase tracking-[0.16em] text-hc-muted hover:text-hc-fg">{label}</a>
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
      </header>

      <main id="main" tabIndex={-1} className="outline-none">
        {/* Hero */}
        <section aria-labelledby="hero-title" className="hc-a">
          <Frame>
            <div className="grid grid-cols-2 border-b border-hc-fg/15 md:grid-cols-3">
              <Label className="px-4 py-3 md:px-8">Certified hiring</Label>
              <Label className="hidden border-l border-hc-fg/15 px-8 py-3 md:block">Evidence-based resume screening</Label>
              <Label className="border-l border-hc-fg/15 px-4 py-3 text-right md:px-8">Open source</Label>
            </div>

            <h1 id="hero-title" className="animate-fade-up px-4 pb-8 pt-10 font-display text-[clamp(3.1rem,14.5vw,11.5rem)] font-normal uppercase leading-[0.88] tracking-[-0.025em] md:px-8 md:pt-14">
              <span className="block">Hire on</span>
              <span className="block italic text-hc-accent">evidence.</span>
            </h1>

            <div className="grid border-t border-hc-fg/15 lg:grid-cols-12">
              <div className="flex flex-col justify-between gap-10 px-4 py-10 md:px-8 lg:col-span-5 lg:py-14">
                <div style={{ '--i': 1 }} className="animate-fade-up">
                  <Label>HireCert</Label>
                  <p className="mt-4 max-w-md text-lg leading-relaxed md:text-xl">
                    Resume screening that shows its working. Every candidate is scored skill by skill against your job,
                    and their claims are checked against GitHub, LinkedIn and the web.
                  </p>
                </div>
                <div style={{ '--i': 2 }} className="animate-fade-up flex min-h-11 flex-wrap gap-3">
                  <AuthActions user={user} loading={loading} size="lg" />
                </div>
              </div>
              <figure className="border-t border-hc-fg/15 lg:col-span-7 lg:border-l lg:border-t-0">
                <img
                  src={dark ? heroDark : heroLight}
                  srcSet={dark ? `${heroDark640} 640w, ${heroDark} 1200w` : `${heroLight640} 640w, ${heroLight} 1200w`}
                  sizes="(min-width: 1440px) 820px, (min-width: 1024px) 58vw, 100vw"
                  width="1200" height="1160" fetchPriority="high" decoding="async"
                  alt="Illustration: a resume under an AI magnifying glass, linked to a network icon and a code icon, beside a green shield with a check mark labelled Verified trust score."
                  className="block h-auto w-full"
                />
                <figcaption className="flex justify-between gap-4 border-t border-hc-fg/15 px-4 py-3 text-xs text-hc-muted md:px-8">
                  <span>Fig. 01</span>
                  <span className="text-right">A resume read against the job, then checked against outside evidence.</span>
                </figcaption>
              </figure>
            </div>
          </Frame>
        </section>

        {/* The problem: words light up as the paragraph scrolls past */}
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
            <ul ref={statsRef} className="grid grid-cols-2 lg:grid-cols-4" aria-label="Product facts">
              {STATS.map(({ n, label, text }, i) => (
                <li key={label} style={{ '--i': i }}
                  className={cn('border-hc-fg/15 px-4 py-10 md:px-8', i % 2 && 'border-l', i > 1 && 'border-t lg:border-t-0', i === 2 && 'lg:border-l')}>
                  <p className="font-display text-[clamp(3.5rem,7vw,6.5rem)] leading-none">{n}</p>
                  <p className="mt-4 text-sm font-medium">{label}</p>
                  <p className="mt-1 text-sm text-hc-muted">{text}</p>
                </li>
              ))}
            </ul>
          </Frame>
        </section>

        {/* How it works */}
        <section id="how" aria-labelledby="how-title" className="hc-a scroll-mt-16">
          <Frame>
            <div className="flex flex-wrap items-end justify-between gap-4 px-4 pb-10 pt-20 md:px-8 md:pt-28">
              <h2 id="how-title" className="font-display text-[clamp(2.6rem,6.5vw,6rem)] uppercase leading-[0.9] tracking-[-0.02em]">How it works</h2>
              <Label>02 · Five steps</Label>
            </div>
            <ol ref={stepsRef} className="grid border-t border-hc-fg/15 sm:grid-cols-2 lg:grid-cols-5">
              {STEPS.map(({ title, text }, i) => (
                <li key={title} style={{ '--i': i }}
                  className="flex flex-col border-b border-hc-fg/15 px-4 py-8 sm:[&:nth-child(even)]:border-l md:px-8 lg:border-b-0 lg:px-6 lg:[&:not(:first-child)]:border-l">
                  <span className="font-display text-sm italic text-hc-accent" aria-hidden="true">{String(i + 1).padStart(2, '0')}</span>
                  <h3 className="mt-6 font-display text-2xl uppercase leading-tight">{title}</h3>
                  <p className="mt-3 text-sm leading-relaxed text-hc-muted">{text}</p>
                </li>
              ))}
            </ol>
          </Frame>
        </section>

        {/* Features: big rows that light up on hover; all text is always visible */}
        <section id="features" aria-labelledby="features-title" className="hc-a scroll-mt-16 border-t border-hc-fg/15">
          <Frame>
            <div className="flex flex-wrap items-end justify-between gap-4 px-4 pb-10 pt-20 md:px-8 md:pt-28">
              <h2 id="features-title" className="font-display text-[clamp(2.6rem,6.5vw,6rem)] uppercase leading-[0.9] tracking-[-0.02em]">What you get</h2>
              <Label>03 · Features</Label>
            </div>
            <ul className="border-t border-hc-fg/15">
              {FEATURES.map(({ title, text }, i) => (
                <li key={title}
                  className="group grid gap-3 border-b border-hc-fg/15 px-4 py-7 transition-colors duration-300 hover:bg-hc-fg hover:text-hc-bg md:px-8 lg:grid-cols-12 lg:items-center lg:gap-8">
                  <span className="text-xs tabular-nums text-hc-muted group-hover:text-hc-bg/70 lg:col-span-1">{String(i + 1).padStart(2, '0')}</span>
                  <h3 className="font-display text-[clamp(1.7rem,3.6vw,3.2rem)] uppercase leading-none tracking-[-0.01em] transition-transform duration-300 motion-safe:group-hover:translate-x-2 lg:col-span-5">
                    {title}
                  </h3>
                  <p className="max-w-xl text-sm leading-relaxed text-hc-muted group-hover:text-hc-bg/85 lg:col-span-5">{text}</p>
                  <ArrowUpRight aria-hidden="true" className="hidden h-6 w-6 justify-self-end opacity-0 transition-opacity duration-300 group-hover:opacity-100 lg:col-span-1 lg:block" strokeWidth={1.25} />
                </li>
              ))}
            </ul>
          </Frame>
        </section>

        {/* Trust and fairness, over a giant faint word */}
        <section id="fairness" aria-labelledby="fairness-title" className="hc-b relative scroll-mt-16 overflow-hidden">
          <p aria-hidden="true"
            className="pointer-events-none absolute inset-x-0 top-1/2 -translate-y-1/2 select-none whitespace-nowrap text-center font-display text-[clamp(5rem,21vw,22rem)] uppercase leading-none text-hc-fg/[0.04]">
            Certified
          </p>
          <Frame className="relative">
            <div className="flex flex-wrap items-end justify-between gap-4 px-4 pb-10 pt-20 md:px-8 md:pt-28">
              <h2 id="fairness-title" className="max-w-4xl font-display text-[clamp(2.6rem,6.5vw,6rem)] uppercase leading-[0.9] tracking-[-0.02em]">
                Fair by <span className="italic text-hc-accent">design</span>
              </h2>
              <Label>04 · Trust</Label>
            </div>
            <ul ref={principlesRef} className="grid border-t border-hc-fg/15 md:grid-cols-2">
              {PRINCIPLES.map(({ title, text }, i) => (
                <li key={title} style={{ '--i': i }}
                  className="border-b border-hc-fg/15 px-4 py-10 md:px-8 md:[&:nth-child(even)]:border-l md:[&:nth-last-child(-n+2)]:border-b-0">
                  <h3 className="font-display text-2xl uppercase leading-tight md:text-3xl">{title}</h3>
                  <p className="mt-3 max-w-md text-sm leading-relaxed text-hc-muted md:text-base">{text}</p>
                </li>
              ))}
            </ul>
          </Frame>
        </section>

        {/* Final call to action */}
        <section aria-labelledby="cta-title" className="hc-a">
          <Frame className="px-4 py-24 text-center md:px-8 md:py-32">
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

      <footer className="hc-b">
        <Frame className="grid gap-8 px-4 py-12 md:grid-cols-3 md:items-end md:px-8">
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
      </footer>
    </div>
  );
};

export default Home;
