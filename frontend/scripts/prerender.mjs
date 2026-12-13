// Runs after `vite build`: renders the public pages (/, /privacy, /terms) to static HTML so
// GitHub Pages serves them with status 200 and real text for search engines.
//   dist/404.html            plain SPA shell (deep links like /jobs/<id>); no canonical, no page text
//   dist/index.html          home
//   dist/privacy/index.html  privacy notice
//   dist/terms/index.html    terms
// The client app replaces the prerendered markup when it starts (createRoot in main.jsx).
import { mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'vite';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const dist = path.join(root, 'dist');
const ssrOut = path.join(root, 'node_modules', '.prerender');
// Public address of the site, for canonical and og:url (self-hosters / Cloudflare Pages can override)
const SITE = (process.env.SITE_URL || process.env.CF_PAGES_URL || 'https://inward17.github.io/ResumeAI/').replace(/\/?$/, '/');

const PAGES = [
  {
    route: '/',
    file: 'index.html',
    url: SITE,
    title: 'HireCert — AI resume screening and candidate verification',
    description: null, // keep index.html's own description
  },
  {
    route: '/privacy',
    file: 'privacy/index.html',
    url: `${SITE}privacy/`, // GitHub Pages redirects /privacy to /privacy/
    title: 'Privacy notice — HireCert',
    description: 'How HireCert handles account and candidate data: what is stored, why, how long it is kept, and how to export or delete it.',
  },
  {
    route: '/terms',
    file: 'terms/index.html',
    url: `${SITE}terms/`,
    title: 'Terms of use — HireCert',
    description: 'Terms for using the hosted HireCert service: acceptable use, AI output, your data, and ending your account.',
  },
];

const escape = (s) => s.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');

const setMeta = (html, attr, key, value) => {
  const re = new RegExp(`(<meta ${attr}="${key}" content=")[^"]*(")`);
  if (!re.test(html)) throw new Error(`index.html has no <meta ${attr}="${key}">`);
  return html.replace(re, `$1${escape(value)}$2`);
};

await build({
  root,
  logLevel: 'warn',
  build: {
    ssr: 'src/entry-server.jsx', outDir: ssrOut, emptyOutDir: true, copyPublicDir: false,
    rollupOptions: { output: { entryFileNames: 'entry-server.mjs' } },
  },
});
const { render } = await import(pathToFileURL(path.join(ssrOut, 'entry-server.mjs')).href);

const shell = await readFile(path.join(dist, 'index.html'), 'utf8');
if (!shell.includes('<div id="root"></div>')) throw new Error('dist/index.html has no empty #root');
// Cloudflare Pages disables automatic SPA fallback to index.html when a top-level 404.html exists.
if (process.env.CF_PAGES !== '1' && process.env.SKIP_404_HTML !== '1') {
  await writeFile(path.join(dist, '404.html'), shell);
}

for (const page of PAGES) {
  let html = shell
    .replace(/<title>[^<]*<\/title>/, `<title>${escape(page.title)}</title>`)
    .replace('</head>', `  <link rel="canonical" href="${page.url}" />\n  </head>`)
    .replace('<div id="root"></div>', `<div id="root">${render(page.route)}</div>`);
  html = setMeta(html, 'property', 'og:url', page.url);
  html = setMeta(html, 'property', 'og:title', page.title);
  html = setMeta(html, 'name', 'twitter:title', page.title);
  if (page.description) {
    html = setMeta(html, 'name', 'description', page.description);
    html = setMeta(html, 'property', 'og:description', page.description);
    html = setMeta(html, 'name', 'twitter:description', page.description);
  }
  const out = path.join(dist, page.file);
  await mkdir(path.dirname(out), { recursive: true });
  await writeFile(out, html);
  console.log(`prerendered ${page.route} -> dist/${page.file}`);
}

await rm(ssrOut, { recursive: true, force: true });
