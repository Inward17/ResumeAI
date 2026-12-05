import React, { useEffect, useId, useLayoutEffect, useRef } from 'react';
import { Braces, Briefcase, GraduationCap } from 'lucide-react';
import { Github, Linkedin } from '../BrandIcons';
import { HireCertMark } from '../brand/HireCertLogo';
import { reducedMotion } from './motion';

/*
 * Hero scene, drawn in code and looped: a resume floats in, an AI scan line sweeps it,
 * five claims fly out to chips and are checked one by one, then a shield and the
 * trust score land. One clock (requestAnimationFrame) walks LOOP seconds; every part
 * with data-at="t1 t2 ..." gets data-st = how many of its times have passed, and CSS
 * transitions in index.css (.hs-*) animate between states. With reduced motion the
 * scene is drawn once at FINAL. The clock stops off-screen, in a hidden tab and when
 * the page's "Pause motion" button is on. All data is fictional.
 */

const LOOP = 10;
const FINAL = 8.8;
const SCORE = 92;
const COUNT_AT = 7.35;
const BEAM = { at: 1, dur: 2.8, from: -14, to: 314 };
const pass = (ly) => +(BEAM.at + ((ly - BEAM.from) / (BEAM.to - BEAM.from)) * BEAM.dur).toFixed(2);

// The resume is laid out flat (250 x 300) and tilted onto the scene with this matrix
const M = [0.9, -0.3, 0.55, 0.58, 30, 270];
const toScene = (x, y) => [M[0] * x + M[2] * y + M[4], M[1] * x + M[3] * y + M[5]];

// Text-line bars on the resume: [x, y, width]
const LINES = [
  [18, 92, 150], [18, 101, 200], [18, 110, 170], [18, 124, 140], [18, 133, 190], [18, 142, 120],
  [18, 212, 160], [18, 221, 110], [18, 252, 180], [18, 261, 150], [18, 270, 200], [18, 279, 120],
];
const PILLS = [[18, 'React', 30], [52, 'Python', 34], [90, 'SQL', 24], [118, 'Docker', 34]];
const SECTIONS = [['Experience', 84], ['Skills', 162], ['Education', 204], ['Projects', 244]];

const CX = 418;
const CW = 172;
const CHIPS = [
  { Icon: Github, label: 'GitHub', value: '32 repos · active', src: [176, 50] },
  { Icon: Linkedin, label: 'LinkedIn', value: 'History matches', src: [216, 50] },
  { Icon: Briefcase, label: 'Experience', value: '4 yrs · 2 roles', src: [200, 101] },
  { Icon: Braces, label: 'Skills', value: 'React · Python · SQL', src: [150, 177] },
  { Icon: GraduationCap, label: 'Education', value: 'B.E. · 2019', src: [170, 216], flag: true },
].map((c, i) => {
  const y = 70 + i * 54;
  const [sx, sy] = toScene(...c.src);
  const out = pass(c.src[1]) + 0.15 + (i === 1 ? 0.2 : 0);
  const spin = 4.1 + i * 0.5;
  return {
    ...c, y, sx, sy,
    at: `${out.toFixed(2)} ${spin} ${(spin + 0.55).toFixed(2)}`,
    wire: `M${sx.toFixed(1)} ${sy.toFixed(1)}C${(sx + 90).toFixed(1)} ${sy.toFixed(1)} ${CX - 90} ${y + 20} ${CX} ${y + 20}`,
  };
});

// Shield outline from the HireCert mark (32-unit box)
const SHIELD = 'M6 4h14l6 6v6.5c0 6.2-4.2 10.6-10 12.5C10.2 27.1 6 22.7 6 16.5V4z';

const HeroScan = ({ paused }) => {
  const ref = useRef(null);
  const numRef = useRef(null);
  const syncRef = useRef(null);
  const pausedRef = useRef(paused);
  const id = useId().replace(/[^a-zA-Z0-9]/g, '');

  useLayoutEffect(() => {
    const root = ref.current;
    const parts = [...root.querySelectorAll('[data-at]')].map((el) => ({ el, at: el.dataset.at.split(' ').map(Number), st: -1 }));
    const apply = (t) => {
      parts.forEach((p) => {
        let st = 0;
        while (st < p.at.length && t >= p.at[st]) st += 1;
        if (st !== p.st) { p.st = st; p.el.dataset.st = st; }
      });
      const k = Math.min(1, Math.max(0, (t - COUNT_AT) / 1.2));
      const v = String(Math.round(SCORE * (1 - (1 - k) ** 3)));
      if (numRef.current.textContent !== v) numRef.current.textContent = v;
    };
    if (reducedMotion() || !('IntersectionObserver' in window)) { apply(FINAL); return undefined; }

    let t = 0;
    let last = 0;
    let frame = 0;
    let visible = false;
    const tick = (now) => {
      t += Math.min(now - last, 100) / 1000; // a long frame gap (tab switch) doesn't skip the story
      last = now;
      if (t >= LOOP) {
        // Snap every part back to its start while the scene is faded out
        t -= LOOP;
        root.setAttribute('data-reset', '');
        apply(t);
        root.getBoundingClientRect();
        root.removeAttribute('data-reset');
      }
      apply(t);
      frame = requestAnimationFrame(tick);
    };
    const sync = () => {
      const run = visible && !document.hidden && !pausedRef.current;
      root.toggleAttribute('data-run', run);
      if (run && !frame) { last = performance.now(); frame = requestAnimationFrame(tick); }
      if (!run && frame) { cancelAnimationFrame(frame); frame = 0; }
    };
    syncRef.current = sync;
    apply(0);
    const io = new IntersectionObserver(([e]) => { visible = e.isIntersecting; sync(); });
    io.observe(root);
    document.addEventListener('visibilitychange', sync);
    return () => {
      io.disconnect();
      document.removeEventListener('visibilitychange', sync);
      cancelAnimationFrame(frame);
      syncRef.current = null;
    };
  }, []);

  useEffect(() => { pausedRef.current = paused; syncRef.current?.(); }, [paused]);

  const [tl, tr, br, bl] = [toScene(0, 0), toScene(250, 0), toScene(250, 300), toScene(0, 300)];
  const shadow = [tl, tr, br, bl].map(([x, y]) => `${x + 14},${y + 24}`).join(' ');

  return (
    <div ref={ref} role="img" className="hs relative"
      aria-label="Animation: an AI scan reads a resume, pulls out its GitHub, LinkedIn, experience, skills and education, checks each claim one by one (one stays unverified), and marks the candidate verified with a trust score of 92."
      style={{ '--y0': `${BEAM.from}px`, '--y1': `${BEAM.to}px`, '--dur': `${BEAM.dur}s` }}>
      <svg viewBox="0 0 600 560" className="block h-auto w-full overflow-visible" aria-hidden="true">
        <defs>
          <linearGradient id={`${id}b`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" style={{ stopColor: 'rgb(var(--hc-accent))', stopOpacity: 0 }} />
            <stop offset="1" style={{ stopColor: 'rgb(var(--hc-accent))', stopOpacity: 0.3 }} />
          </linearGradient>
          <clipPath id={`${id}c`}><rect width="250" height="300" /></clipPath>
          <filter id={`${id}s`} x="-20%" y="-20%" width="140%" height="140%"><feGaussianBlur stdDeviation="14" /></filter>
        </defs>

        <g className="hs-scene" data-at={`0.1 ${LOOP - 0.9}`}>
          <polygon points={shadow} filter={`url(#${id}s)`} className="hs-shadow" />

          {/* Resume */}
          <g className="hs-card" data-at="0.1">
            <g transform={`matrix(${M.join(' ')})`}>
              <rect x="-5.6" y="9.2" width="250" height="300" className="fill-hc-accent" />
              <rect width="250" height="300" className="fill-hc-card stroke-hc-fg/15" strokeWidth="1" />
              <rect width="250" height="4" className="fill-hc-accent" />
              <text x="18" y="36" className="fill-hc-fg font-display text-[19px] font-semibold tracking-[0.02em]">
                RESUME <tspan className="fill-hc-muted font-normal">— J. Doe</tspan>
              </text>
              <text x="18" y="53" className="fill-hc-muted text-[7px]">jdoe@example.com</text>
              <text x="232" y="53" textAnchor="end" className="fill-hc-muted text-[7px]">GitHub · LinkedIn</text>
              <rect x="18" y="62" width="214" height="0.8" className="fill-hc-fg/20" />
              {SECTIONS.map(([s, y]) => (
                <text key={s} x="18" y={y} className="fill-hc-fg text-[7px] font-semibold uppercase tracking-[0.16em]">{s}</text>
              ))}
              {LINES.map(([x, y, w]) => (
                <rect key={y} x={x} y={y} width={w} height="4" className="hs-ln" data-at={`${pass(y)} ${pass(y) + 0.5}`} />
              ))}
              {PILLS.map(([x, s, w]) => (
                <g key={s}>
                  <rect x={x} y="170" width={w} height="12" className="hs-ln" data-at={`${pass(176)} ${pass(176) + 0.5}`} />
                  <text x={x + w / 2} y="178.5" textAnchor="middle" className="fill-hc-fg text-[6.5px] font-medium">{s}</text>
                </g>
              ))}

              {/* Scan line, clipped to the page, and the AI lens riding on it */}
              <g clipPath={`url(#${id}c)`}>
                <g className="hs-beam" data-at={`${BEAM.at} ${BEAM.at + BEAM.dur + 0.05}`}>
                  <rect x="0" y="-46" width="250" height="46" fill={`url(#${id}b)`} />
                  <rect x="0" y="-1" width="250" height="2" className="fill-hc-accent" />
                </g>
              </g>
              <g className="hs-beam" data-at={`${BEAM.at} ${BEAM.at + BEAM.dur + 0.05}`}>
                <line x1="206" y1="18" x2="236" y2="44" strokeWidth="6" strokeLinecap="round" className="stroke-hc-fg/70" />
                <circle cx="190" cy="0" r="27" strokeWidth="3" className="fill-hc-card/50 stroke-hc-fg/70" />
                <circle cx="190" cy="0" r="22" strokeWidth="1" className="fill-hc-accent/15 stroke-hc-accent" />
                <text x="190" y="5" textAnchor="middle" className="fill-hc-accent text-[14px] font-bold tracking-[0.04em]">AI</text>
              </g>
            </g>
          </g>

          {/* Extracted claims */}
          {CHIPS.map(({ Icon, label, value, flag, y, sx, sy, at, wire }) => (
            <g key={label} className="hs-x" data-at={at} data-flag={flag ? '' : undefined}>
              <path d={wire} pathLength="1" fill="none" strokeWidth="1.25" className="hs-wire stroke-hc-accent/60" />
              <circle cx={sx} cy={sy} r="3" className="hs-dot fill-hc-accent" />
              <g className="hs-chip">
                <rect x={CX} y={y} width={CW} height="40" strokeWidth="1" className="hs-box fill-hc-card stroke-hc-fg/15" />
                <Icon x={CX + 11} y={y + 13} width="14" height="14" size={14} className="text-hc-accent" />
                <text x={CX + 34} y={y + 16} className="fill-hc-muted text-[7px] font-medium uppercase tracking-[0.16em]">{label}</text>
                <text x={CX + 34} y={y + 30} className="fill-hc-fg text-[11.5px] font-medium">{value}</text>
                <g transform={`translate(${CX + CW - 16} ${y + 20})`}>
                  <circle r="4.5" fill="none" strokeWidth="1.25" className="hs-pend stroke-hc-fg/30" />
                  <circle r="6" pathLength="10" fill="none" strokeWidth="1.75" strokeDasharray="6 4" strokeLinecap="round" className="hs-spin stroke-hc-accent" />
                  {flag ? (
                    <g className="hs-ok">
                      <circle r="7.5" className="fill-hc-warn" />
                      <path d="M0 -3.6v4" strokeWidth="1.8" strokeLinecap="round" className="stroke-hc-card" />
                      <circle cy="3.2" r="1.05" className="fill-hc-card" />
                    </g>
                  ) : (
                    <g className="hs-ok">
                      <circle r="7.5" className="fill-hc-accent" />
                      <path d="M-3.2 0.2l2.1 2.1 4.2-4.3" pathLength="1" fill="none" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" className="hs-tick stroke-hc-card" />
                    </g>
                  )}
                </g>
                {flag && (
                  <text x={CX + CW - 30} y={y + 16} textAnchor="end" className="hs-tag fill-hc-warn text-[6.5px] font-semibold uppercase tracking-[0.14em]">Unverified</text>
                )}
              </g>
            </g>
          ))}

          {/* Verdict */}
          <g className="hs-shield" data-at="7">
            <circle cx="140" cy="100" r="46" fill="none" strokeWidth="1.5" className="hs-pulse stroke-hc-accent" />
            <g transform="translate(92 50.5) scale(3)">
              <path d={SHIELD} className="fill-hc-accent" />
              <path d="M20 4l6 6h-6z" className="fill-hc-card" opacity="0.55" />
              <path d="M11 16.6l3.6 3.6 7-7.2" pathLength="1" fill="none" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" className="hs-tick stroke-hc-card" />
            </g>
          </g>
          <g className="hs-rise" data-at="7.2">
            <text x="140" y="180" textAnchor="middle" className="fill-hc-fg font-display text-[25px] font-semibold tracking-[0.08em]">VERIFIED</text>
            <text x="140" y="197" textAnchor="middle" className="fill-hc-muted text-[8px] uppercase tracking-[0.14em]">4 of 5 claims checked · 1 flagged</text>
          </g>
        </g>
      </svg>

      {/* Trust score (HTML so it stays readable on phones) */}
      <div className="hc-par absolute bottom-[3%] left-0" style={{ '--d': 28 }}>
        <div className="hs-rise flex items-center gap-3 border border-hc-fg/15 bg-hc-card/90 py-2.5 pl-2.5 pr-4 shadow-[0_20px_40px_-20px_rgb(0_0_0/0.4)] backdrop-blur"
          data-at={`7.2 ${LOOP - 0.9}`} aria-hidden="true">
          <span className="relative inline-grid h-[46px] w-[46px] shrink-0 place-items-center">
            <svg viewBox="0 0 36 36" className="absolute inset-0 -rotate-90">
              <circle cx="18" cy="18" r="15.5" fill="none" strokeWidth="2.5" className="stroke-hc-fg/10" />
              <circle cx="18" cy="18" r="15.5" fill="none" pathLength="100" strokeWidth="2.5" strokeDasharray="100"
                className="hs-ring stroke-hc-accent" style={{ '--to': 100 - SCORE }} />
            </svg>
            <span ref={numRef} className="text-[0.72rem] font-semibold tabular-nums">{SCORE}</span>
          </span>
          <span>
            <span className="block text-[0.6rem] font-medium uppercase tracking-[0.16em] text-hc-muted">Trust score</span>
            <span className="mt-0.5 flex items-center gap-1.5 text-sm font-medium">
              <HireCertMark className="h-4 w-4" /> J. Doe · verified
            </span>
          </span>
        </div>
      </div>
    </div>
  );
};

export default HeroScan;
