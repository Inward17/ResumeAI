import { createHash } from 'node:crypto';
import path from 'node:path';
import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

/**
 * Content security policy, written into the built pages as a <meta> tag because GitHub Pages
 * can't send headers. Only our own files, the inline scripts in index.html (by hash) and
 * Google's sign-in script may run, so text that slips into a page can't run as code.
 * Not in the dev server: hot reload needs inline scripts.
 */
const contentSecurityPolicy = (env) => ({
  name: 'content-security-policy',
  apply: 'build',
  transformIndexHtml: {
    order: 'post',
    handler(html) {
      // Browsers hash the text with LF line ends, whatever the file has
      const inline = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)]
        .map(([, code]) => `'sha256-${createHash('sha256').update(code.replace(/\r\n?/g, '\n')).digest('base64')}'`);
      const api = new URL(env.VITE_API_URL || 'http://localhost:8000', 'http://localhost').origin;
      const policy = {
        'default-src': ["'self'"],
        'script-src': ["'self'", ...inline, 'https://apis.google.com'],
        'style-src': ["'self'", "'unsafe-inline'", 'https://fonts.googleapis.com'],
        'font-src': ["'self'", 'https://fonts.gstatic.com'],
        'img-src': ["'self'", 'data:', 'blob:', 'https:'], // profile pictures and project screenshots, from any site
        'connect-src': ["'self'", api, 'https://identitytoolkit.googleapis.com', 'https://securetoken.googleapis.com', 'https://apis.google.com'],
        // Firebase sign-in, and the operator's Grafana dashboard, whose address the server gives at run time
        'frame-src': ["'self'", 'https:', 'http://localhost:*', 'http://127.0.0.1:*'],
        'object-src': ["'none'"],
        'base-uri': ["'self'"],
        'form-action': ["'self'"],
      };
      const content = Object.entries(policy).map(([k, v]) => `${k} ${v.join(' ')}`).join('; ');
      const charset = '<meta charset="utf-8" />'; // first, so it covers everything after it
      if (!html.includes(charset)) throw new Error('index.html has no charset tag to put the content security policy after');
      return html.replace(charset, () => `${charset}\n    <meta http-equiv="Content-Security-Policy" content="${content}" />`);
    },
  },
});

export default defineConfig(({ mode }) => ({
  // GitHub Pages serves the app from /<repo>/; CI sets VITE_BASE_PATH
  base: process.env.VITE_BASE_PATH || '/',
  plugins: [react(), contentSecurityPolicy(loadEnv(mode, __dirname))],
  resolve: {
    alias: { '@': path.resolve(__dirname, 'src') },
  },
  // Port 3000 matches the backend's default CORS_ORIGINS; if it is taken, stop instead of moving to a port the backend refuses
  server: { port: 3000, strictPort: true },
  preview: { port: 3000, strictPort: true },
  build: {
    outDir: 'dist',
    rollupOptions: {
      output: {
        // Long-lived vendor chunks; pages are lazy-loaded in App.jsx
        // Vite 8 (Rolldown) takes only the function form
        manualChunks(id) {
          if (/node_modules[\\/](react|react-dom|react-router|react-router-dom|scheduler)[\\/]/.test(id)) return 'react';
          if (/node_modules[\\/](firebase|@firebase)[\\/]/.test(id)) return 'firebase';
          return undefined;
        },
      },
    },
  },
}));
