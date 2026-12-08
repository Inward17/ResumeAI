import React, { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { ArrowRight, CalendarClock, Globe, MessageSquareText, Pause, Play, ShieldCheck } from 'lucide-react';
import { useAuth } from '../hooks/useAuth';
import { useReveal } from '../hooks/useReveal';
import HireCertLogo, { HireCertMark } from './brand/HireCertLogo';
import { Github, Linkedin } from './BrandIcons';
import { ThemeToggle } from './Sidebar';
import { cn } from '../lib/utils';
import {
  reducedMotion, useActiveSection, useActiveStep, usePageProgress, useParallax, useSpotlight,
} from './landing/motion';
import { DossierMock, Ring, ScorecardMock, SkillMatchMock } from './landing/Mockups';
import HeroScan from './landing/HeroScan';

/*
 * Public landing page, branded HireCert ("certified hiring"). The signed-in app is
 * still called ResumeAI. Colours come from the .hc-a / .hc-b section tones in
 * index.css, motion from landing/motion.js (off with reduced motion).
 */

const TITLE = 'HireCert · Certified hiring';

const NAV = [
  { href: '#how', label: 'How it works' },
  { href: '#features', label: 'Features' },
];
const SECTION_IDS = NAV.map(({ href }) => href.slice(1));

const SIGNALS = [
  'GitHub repos checked',
  'LinkedIn history matched',
  'Web presence searched',
  'Skills proven in work, not keywords',
  'Missing scores shown as —',
];

const STEPS = [
  { title: 'Upload & match', text: 'Drop a batch of PDF, DOCX or TXT resumes. Each required skill is scored against what the resume actually shows.', Mock: SkillMatchMock },
  { title: 'Verify claims', text: "Claims are checked against the candidate's GitHub, LinkedIn and the web into one clear credibility score.", Mock: DossierMock },
  { title: 'Interview & decide', text: 'Use tailored questions, a live fact checker, calendar scheduling and structured scorecards to decide with confidence.', Mock: ScorecardMock },
];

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

// Centered page frame: full-width on phones, ~10-11% side breathing room on laptop/desktop (no side borders)
const Frame = ({ className, children }) => (
  <div className={cn('mx-auto w-full max-w-6xl md:w-[84%] lg:w-[78%]', className)}>{children}</div>
);

// Section title that rises out of a mask when it scrolls into view
const SectionHead = ({ id, label, children, className }) => {
  const ref = useReveal();
  return (
    <div ref={ref} className={cn('flex flex-wrap items-end justify-between gap-4 px-4 pb-8 pt-16 md:px-8 md:pt-24', className)}>
      <h2 id={id} className="max-w-5xl font-display text-[clamp(2.4rem,6vw,5rem)] uppercase leading-[0.9] tracking-[-0.02em]">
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
      <div className="mx-auto grid h-16 w-full grid-cols-[1fr_auto_1fr] items-center gap-3 px-4 md:px-8">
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
      </div>
      <div ref={progressRef} aria-hidden="true" className="absolute inset-x-0 -bottom-px h-[2px] origin-left bg-hc-accent" style={{ transform: 'scaleX(0)' }} />
    </header>
  );
};

const Hero = ({ user, loading, paused }) => {
  const parallaxRef = useParallax();
  return (
    <section aria-labelledby="hero-title" className="hc-a hc-grain">
      <Frame className="flex min-h-[calc(100svh-4rem-3.5rem)] flex-col">
        <div className="border-b border-hc-fg/15 px-4 py-3 md:px-8">
          <Label>Certified hiring · Evidence-based resume screening</Label>
        </div>

        <div className="grid flex-1 lg:grid-cols-12">
          <div className="flex flex-col justify-between gap-10 px-4 pb-10 pt-10 md:px-8 lg:col-span-7 lg:pb-12 lg:pt-14">
            <h1 id="hero-title" className="font-display text-[clamp(2.8rem,12vw,6.25rem)] font-normal uppercase leading-[0.88] tracking-[-0.025em] lg:text-[min(6vw,5.75rem)]">
              <span className="hc-mask"><span style={{ '--i': 0 }}>Hire on</span></span>{' '}
              <span className="hc-mask"><span style={{ '--i': 1 }} className="italic text-hc-accent">evidence.</span></span>
            </h1>
            <div className="grid gap-8 xl:grid-cols-2 xl:items-end">
              <p style={{ '--i': 3 }} className="animate-fade-up max-w-md text-lg leading-relaxed md:text-xl">
                Every candidate is scored skill by skill against your job, with claims verified against GitHub, LinkedIn and the web.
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
                <HeroScan paused={paused} />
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
    <div className="hc-b border-b border-hc-fg/15">
      <Frame className="flex h-14 items-stretch motion-reduce:h-auto motion-reduce:py-3">
        <div className="flex min-w-0 flex-1 items-center overflow-hidden">
          <div className="hc-marquee">{items(false)}{items(true)}</div>
        </div>
        <button type="button" onClick={onToggle} aria-pressed={paused}
          className="flex shrink-0 items-center gap-2 border-l border-hc-fg/15 px-4 text-[0.65rem] font-medium uppercase tracking-[0.16em] text-hc-muted hover:text-hc-fg motion-reduce:hidden">
          {paused ? <Play className="h-3.5 w-3.5" aria-hidden="true" /> : <Pause className="h-3.5 w-3.5" aria-hidden="true" />}
          <span className="hidden sm:inline">{paused ? 'Play' : 'Pause'} motion</span>
          <span className="sr-only sm:hidden">Pause motion</span>
        </button>
      </Frame>
    </div>
  );
};

// Sticky step list on the left, matching mockup on the right (stacked on small screens)
const How = () => {
  const [triggersRef, active] = useActiveStep();
  return (
    <section id="how" aria-labelledby="how-title" className="hc-b scroll-mt-16">
      <Frame>
        <SectionHead id="how-title" label="01 · Three steps">How it works</SectionHead>
        <div className="border-t border-hc-fg/15 lg:grid lg:grid-cols-12">
          <div className="lg:col-span-5 lg:border-r lg:border-hc-fg/15">
            <ol className="lg:sticky lg:top-16 lg:flex lg:h-[calc(100svh-4rem)] lg:flex-col lg:justify-center lg:gap-2">
              {STEPS.map(({ title, text, Mock }, i) => (
                <li key={title} className={cn('relative border-b border-hc-fg/15 px-4 py-8 last:border-0 md:px-8 lg:border-0 lg:py-5',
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
            <div className="sticky top-16 flex h-[calc(100svh-4rem)] items-center justify-center px-6 xl:px-10">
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
    className={cn('hc-card flex flex-col border border-hc-fg/15 bg-hc-card p-6 md:p-8', dark && 'hc-b border-transparent', className)}>
    <span className="hc-edge" aria-hidden="true" />
    {dark && <span className="hc-spot" aria-hidden="true" />}
    {children}
    <div className={cn(children && 'mt-auto pt-8')}>
      {Icon && <span className="mb-8 grid h-10 w-10 place-items-center border border-hc-fg/15 text-hc-accent"><Icon className="h-5 w-5" strokeWidth={1.5} aria-hidden="true" /></span>}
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
        <SectionHead id="features-title" label="02 · Features">What you get</SectionHead>
        <div ref={spotRef} className="border-t border-hc-fg/15 px-4 py-10 md:px-8 lg:py-16">
          <ul ref={revealRef} className="hc-stagger grid gap-4 md:grid-cols-2">
            <Card i={0} dark title="Credibility checks"
              text="GitHub authenticity, LinkedIn history matching, and web verification combined into one credibility score.">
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
            <Card i={1} icon={ShieldCheck} title="Evidence over keywords"
              text="Skills are scored against real resume evidence, with missing scores shown as — instead of 0. Blind screening hides identity until Interview." />
            <Card i={2} icon={MessageSquareText} title="Interview kit & scorecards"
              text="Role-tailored questions, a live fact checker for any claim, and blind-until-submitted interviewer scorecards." />
            <Card i={3} icon={CalendarClock} title="Scheduling, reports & MCP"
              text="Google and Microsoft calendar booking, hiring funnel CSV exports, and an authenticated MCP server for AI assistants." />
          </ul>
        </div>
      </Frame>
    </section>
  );
};

/* ── Page ──────────────────────────────────────────────────────────────── */

const Home = () => {
  const { user, loading } = useAuth();
  const [paused, setPaused] = useState(false);
  useLandingHead();

  return (
    <div className={cn('hc-a min-h-[100dvh] overflow-x-clip font-sans', paused && 'hc-paused')}>
      <a href="#main" className="sr-only z-50 bg-hc-fg px-4 py-2 text-sm text-hc-bg focus:not-sr-only focus:fixed focus:left-3 focus:top-3">
        Skip to content
      </a>

      <Header user={user} loading={loading} />

      <main id="main" tabIndex={-1} className="outline-none">
        <Hero user={user} loading={loading} paused={paused} />
        <Marquee paused={paused} onToggle={() => setPaused((p) => !p)} />
        <How />
        <Features />

        {/* Final call to action */}
        <section aria-labelledby="cta-title" className="hc-b">
          <Frame className="px-4 py-20 text-center md:px-8 md:py-24">
            <HireCertMark className="mx-auto mb-6 h-11 w-11" />
            <h2 id="cta-title" className="mx-auto max-w-4xl font-display text-[clamp(2.4rem,6.5vw,5.5rem)] uppercase leading-[0.9] tracking-[-0.02em]">
              Start hiring on <span className="italic text-hc-accent">evidence</span>
            </h2>
            <p className="mx-auto mt-5 max-w-md text-hc-muted">Create a job, drop in your resumes and see the evidence behind every score.</p>
            <div className="mt-8 flex min-h-11 flex-wrap justify-center gap-3">
              <AuthActions user={user} loading={loading} size="lg" />
            </div>
          </Frame>
        </section>
      </main>

      <footer className="hc-a hc-grain border-t border-hc-fg/15">
        <Frame className="grid gap-6 px-4 py-10 md:grid-cols-3 md:items-center md:px-8">
          <div>
            <HireCertLogo variant="mono" markClassName="h-6 w-6" />
            <p className="mt-2 text-xs text-hc-muted">Certified hiring. Formerly ResumeAI.</p>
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
