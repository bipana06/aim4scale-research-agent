import { createContext, useCallback, useContext, useEffect, useState } from "react";
import { Route, Routes } from "react-router-dom";
import { api, Session } from "./api";
import Sidebar from "./components/Sidebar";
import NewResearch from "./pages/NewResearch";
import Workspace from "./pages/Workspace";

interface SessionsContext {
  sessions: Session[];
  refreshSessions: () => void;
}

const Context = createContext<SessionsContext>({ sessions: [], refreshSessions: () => {} });
export const useSessions = () => useContext(Context);

export default function App() {
  const [sessions, setSessions] = useState<Session[]>([]);
  const [error, setError] = useState<string | null>(null);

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
    <Context.Provider value={{ sessions, refreshSessions }}>
      <div className="app">
        <Sidebar sessions={sessions} />
        <main className="main">
          {error && <div className="banner error">Can't reach the backend: {error}. Is it running on port 8000?</div>}
          <Routes>
            <Route path="/" element={<NewResearch />} />
            <Route path="/new" element={<NewResearch />} />
            <Route path="/sessions/:id" element={<Workspace />} />
          </Routes>
        </main>
      </div>
    </Context.Provider>
  );
}
