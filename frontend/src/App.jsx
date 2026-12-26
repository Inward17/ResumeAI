import React, { Suspense, lazy, useEffect, useRef } from "react";
import { BrowserRouter, Routes, Route, Outlet, useLocation } from "react-router-dom";
import { AuthProvider } from "./context/AuthContext";
import { isFirebaseConfigured } from "./firebase";
import Login from "./components/auth/Login";
import Register from "./components/auth/Register";
import ProtectedRoute, { PublicOnlyRoute } from "./components/auth/ProtectedRoute";
import ConfigMissing from "./components/ConfigMissing";
import Home from "./components/Home";
import NotFound from "./components/NotFound";
import Sidebar from "./components/Sidebar";
import ErrorBoundary from "./components/ErrorBoundary";
import ProductTour from "./components/ProductTour";
import TopNavbar from "./components/TopNavbar";
import VerifyEmailBanner from "./components/auth/VerifyEmailBanner";
import { Toaster } from "./components/ui/toaster";
import { PageSkeleton } from "./components/ui/skeleton";

// Pages load on demand to keep the first download small
const Dashboard = lazy(() => import("./components/Dashboard"));
const JobPostings = lazy(() => import("./components/JobPostings"));
const CandidatePipeline = lazy(() => import("./components/CandidatePipeline"));
const Profile = lazy(() => import("./components/Profile"));
const Settings = lazy(() => import("./components/Settings"));
const Interviews = lazy(() => import("./components/Interviews"));
const QAPage = lazy(() => import("./components/QAPage"));
const JoinOrg = lazy(() => import("./components/JoinOrg"));
const PublicSchedule = lazy(() => import("./components/PublicSchedule"));
const Reports = lazy(() => import("./components/Reports"));
const Privacy = lazy(() => import("./components/Legal").then((m) => ({ default: m.Privacy })));
const Terms = lazy(() => import("./components/Legal").then((m) => ({ default: m.Terms })));

// Only the public pages may be indexed. The served HTML never says noindex
// (404.html is the shell for every deep link), so the tag is added here.
const INDEXABLE = new Set(["/", "/privacy", "/terms"]);

function RobotsMeta() {
  const { pathname } = useLocation();
  const indexable = INDEXABLE.has(pathname.replace(/(.)\/$/, "$1"));
  useEffect(() => {
    if (indexable) return undefined;
    const meta = document.createElement("meta");
    meta.name = "robots";
    meta.content = "noindex";
    document.head.appendChild(meta);
    return () => meta.remove();
  }, [indexable]);
  return null;
}

// Browser tab and screen-reader page names (the homepage sets its own)
const TITLES = [
  [/^\/login/, "Sign in"], [/^\/register/, "Create an account"], [/^\/schedule\//, "Choose an interview time"],
  [/^\/privacy/, "Privacy notice"], [/^\/terms/, "Terms of use"], [/^\/dashboard/, "Overview"],
  [/^\/jobs\/[^/]+\/candidates\//, "Interview"], [/^\/jobs\/[^/]+/, "Candidates"], [/^\/jobs/, "Jobs"],
  [/^\/interviews/, "Interviews"], [/^\/reports/, "Reports"], [/^\/settings/, "Settings"],
  [/^\/profile/, "Profile"], [/^\/join\//, "Join a workspace"],
];

function PageTitle() {
  const { pathname } = useLocation();
  useEffect(() => {
    if (pathname !== "/") document.title = `${TITLES.find(([re]) => re.test(pathname))?.[1] || "Page not found"} — HireCert`;
  }, [pathname]);
  return null;
}

// Layout for signed-in pages: sidebar (desktop) or header + bottom nav (phone)
function AppLayout() {
  const { pathname } = useLocation();
  const mainRef = useRef(null);

  // The page scrolls inside <main>, so reset it on navigation
  useEffect(() => {
    mainRef.current?.scrollTo(0, 0);
  }, [pathname]);

  return (
    <div className="flex h-[100dvh] flex-col bg-canvas md:flex-row">
      <a href="#main" className="sr-only z-50 rounded-lg bg-surface px-3 py-2 text-sm font-medium focus:not-sr-only focus:absolute focus:left-3 focus:top-3">
        Skip to content
      </a>
      <Sidebar />
      <ProductTour />
      <div className="relative order-first flex min-h-0 min-w-0 flex-1 flex-col md:order-none">
        <TopNavbar />
        <VerifyEmailBanner />
        {/* relative: absolutely positioned children (sr-only captions) stay inside this scroller instead of growing the page */}
        <main id="main" ref={mainRef} className="relative flex-1 overflow-y-auto">
          <div key={pathname} className="h-full animate-fade-in">
            {/* One page failing (often its file, offline or after a release) leaves the menu usable; the key above resets it */}
            <ErrorBoundary inPage>
              <Suspense fallback={<PageSkeleton />}>
                <Outlet />
              </Suspense>
            </ErrorBoundary>
          </div>
        </main>
      </div>
    </div>
  );
}

function App() {
  if (!isFirebaseConfigured) return <ConfigMissing />;

  return (
    <AuthProvider>
      <BrowserRouter basename={import.meta.env.BASE_URL.replace(/\/$/, '')}>
        <RobotsMeta />
        <PageTitle />
        <Routes>
          {/* Homepage: open to everyone, signed in or not */}
          <Route path="/" element={<Home />} />

          {/* Public routes */}
          <Route element={<PublicOnlyRoute />}>
            <Route path="/login" element={<Login />} />
            <Route path="/register" element={<Register />} />
          </Route>

          {/* Candidate's interview scheduling link: no sign-in */}
          <Route path="/schedule/:token" element={<Suspense fallback={<PageSkeleton />}><PublicSchedule /></Suspense>} />

          {/* Privacy notice and terms: public */}
          <Route path="/privacy" element={<Suspense fallback={<PageSkeleton />}><Privacy /></Suspense>} />
          <Route path="/terms" element={<Suspense fallback={<PageSkeleton />}><Terms /></Suspense>} />

          {/* Signed-in routes */}
          <Route element={<ProtectedRoute><AppLayout /></ProtectedRoute>}>
            <Route path="/dashboard" element={<Dashboard />} />
            <Route path="/jobs" element={<JobPostings />} />
            <Route path="/jobs/:jobId" element={<CandidatePipeline />} />
            <Route path="/jobs/:jobId/candidates/:candidateId/interview" element={<QAPage />} />
            <Route path="/interviews" element={<Interviews />} />
            <Route path="/reports" element={<Reports />} />
            <Route path="/settings" element={<Settings />} />
            <Route path="/profile" element={<Profile />} />
            <Route path="/join/:token" element={<JoinOrg />} />
          </Route>

          <Route path="*" element={<NotFound />} />
        </Routes>
      </BrowserRouter>
      <Toaster />
    </AuthProvider>
  );
}

export default App;
