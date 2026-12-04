import { createContext, CSSProperties, useCallback, useContext, useEffect, useState } from "react";
import { Route, Routes } from "react-router-dom";
import { api, AuthStatus, Session } from "./api";
import Sidebar from "./components/Sidebar";
import { Resizer, useStoredWidth } from "./components/ui";
import About from "./pages/About";
import Login from "./pages/Login";
import NewResearch from "./pages/NewResearch";
import Workspace from "./pages/Workspace";

interface SessionsContext {
  sessions: Session[];
  refreshSessions: () => void;
  signOut?: () => void; // set when the server asks for a password
}

const Context = createContext<SessionsContext>({ sessions: [], refreshSessions: () => {} });
export const useSessions = () => useContext(Context);

// Shows the login until the server says this browser may use the app.
export default function Gate() {
  const [auth, setAuth] = useState<AuthStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const check = useCallback(() => {
    api.authStatus().then((a) => { setAuth(a); setError(null); }).catch((e) => setError(String(e.message || e)));
  }, []);
  useEffect(() => {
    check();
    const expired = () => setAuth((a) => a && { ...a, authenticated: false });
    window.addEventListener("auth-required", expired);
    return () => window.removeEventListener("auth-required", expired);
  }, [check]);

  if (error) return <div className="page"><div className="banner error">Can't reach the backend: {error}</div></div>;
  if (!auth) return null;
  if (!auth.authenticated) {
    if (!auth.required) {
      return <div className="page"><div className="banner error">This server only accepts its own computer until a login password is set.</div></div>;
    }
    return <Login onSignedIn={check} />;
  }
  const signOut = auth.required ? () => api.logout().finally(check) : undefined;
  return <App signOut={signOut} />;
}

function App({ signOut }: { signOut?: () => void }) {
  const [sessions, setSessions] = useState<Session[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [sidebarWidth, setSidebarWidth] = useStoredWidth("sidebar-width", 248, 200, 420);

  const refreshSessions = useCallback(() => {
    api.sessions().then((s) => { setSessions(s); setError(null); }).catch((e) => setError(String(e.message || e)));
  }, []);

  useEffect(() => {
    refreshSessions();
    // Keep statuses in the history list current while anything is running.
    const timer = setInterval(refreshSessions, 8000);
    return () => clearInterval(timer);
  }, [refreshSessions]);

  return (
    <Context.Provider value={{ sessions, refreshSessions, signOut }}>
      <div className="app" style={{ "--sidebar-w": `${sidebarWidth}px` } as CSSProperties}>
        <div className="sidebar-wrap">
          <Sidebar sessions={sessions} />
          <Resizer edge="right" width={sidebarWidth} onChange={setSidebarWidth} min={200} max={420} initial={248} />
        </div>
        <main className="main">
          {error && <div className="banner error">Can't reach the backend: {error}. Is it running on port 8000?</div>}
          <Routes>
            <Route path="/" element={<NewResearch />} />
            <Route path="/new" element={<NewResearch />} />
            <Route path="/sessions/:id" element={<Workspace />} />
            <Route path="/about" element={<About />} />
          </Routes>
        </main>
      </div>
    </Context.Provider>
  );
}
