// Server render of the public pages, used only by scripts/prerender.mjs at build time.
// The signed-in app is not rendered here. Auth is "loading" so the markup matches what
// the client shows before Firebase answers (no Sign in buttons that then disappear).
import React from 'react';
import { renderToString } from 'react-dom/server';
import { StaticRouter, Routes, Route } from 'react-router-dom';
import { AuthContext } from './context/AuthContext';
import Home from './components/Home';
import { Privacy, Terms } from './components/Legal';

const basename = import.meta.env.BASE_URL.replace(/\/$/, '');

export const render = (route) => renderToString(
  <AuthContext.Provider value={{ user: null, loading: true }}>
    <StaticRouter basename={basename} location={basename + route}>
      <Routes>
        <Route path="/" element={<Home />} />
        <Route path="/privacy" element={<Privacy />} />
        <Route path="/terms" element={<Terms />} />
      </Routes>
    </StaticRouter>
  </AuthContext.Provider>,
);
