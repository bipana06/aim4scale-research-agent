import { AnimatePresence, motion } from "framer-motion";
import { useEffect, useRef, useState } from "react";
import { NavLink, useLocation, useNavigate } from "react-router-dom";
import { api, Session } from "../api";
import { useSessions } from "../App";
import Credit from "./Credit";
import { Dots, Info, Pencil, Plus, Trash } from "./icons";
import { StatusPill, sessionName, sessionStatus, shortDate } from "./ui";

export default function Sidebar({ sessions }: { sessions: Session[] }) {
  const navigate = useNavigate();
  const { signOut } = useSessions();
  return (
    <aside className="sidebar">
      <div className="brand">
        <a className="logo-link" href="https://aimforscale.org" target="_blank" rel="noopener noreferrer" title="Visit aimforscale.org (opens in a new tab)">
          <img className="brand-logo" src="/aim-logo.svg" alt="AIM for Scale" />
        </a>
        <div className="brand-text">
          <strong>Country</strong>
          <span>research agent</span>
        </div>
      </div>
      <motion.button className="primary wide new-button" whileTap={{ scale: 0.98 }} onClick={() => navigate("/new")}>
        <Plus size={16} /> New research
      </motion.button>
      <div className="history-title"><span>Research history</span><span>{sessions.length || ""}</span></div>
      <nav className="history">
        {sessions.length === 0 && <p className="empty-history">No research yet.</p>}
        <AnimatePresence initial={false}>
          {sessions.map((s, i) => (
            <motion.div key={s.id} layout initial={{ opacity: 0, x: -8 }} animate={{ opacity: 1, x: 0 }}
                        exit={{ opacity: 0, height: 0 }} transition={{ duration: 0.2, delay: Math.min(i, 10) * 0.02 }}>
              <HistoryItem session={s} />
            </motion.div>
          ))}
        </AnimatePresence>
      </nav>
      <Credit className="in-sidebar" />
      <div className="sidebar-foot">
        <NavLink to="/about" className={({ isActive }) => "about-link" + (isActive ? " active" : "")}>
          <Info size={15} /> About this agent
        </NavLink>
        {signOut && <button className="signout" onClick={signOut}>Sign out</button>}
      </div>
    </aside>
  );
}

function HistoryItem({ session }: { session: Session }) {
  const { refreshSessions } = useSessions();
  const navigate = useNavigate();
  const location = useLocation();
  const [menu, setMenu] = useState<{ top?: number; bottom?: number; left: number } | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [title, setTitle] = useState(sessionName(session));
  const [error, setError] = useState<string | null>(null);
  const ref = useRef<HTMLDivElement>(null);

  // Close the menu on a click elsewhere.
  useEffect(() => {
    if (!menu) return;
    const close = (e: MouseEvent) => { if (!ref.current?.contains(e.target as Node)) { setMenu(null); setConfirming(false); } };
    const dismiss = () => { setMenu(null); setConfirming(false); };
    document.addEventListener("mousedown", close);
    window.addEventListener("resize", dismiss);
    document.querySelector(".history")?.addEventListener("scroll", dismiss);
    return () => {
      document.removeEventListener("mousedown", close);
      window.removeEventListener("resize", dismiss);
      document.querySelector(".history")?.removeEventListener("scroll", dismiss);
    };
  }, [menu]);

  async function rename() {
    setRenaming(false);
    const clean = title.trim();
    if (!clean || clean === sessionName(session)) return setTitle(sessionName(session));
    try {
      await api.renameSession(session.id, clean);
      setError(null);
    } catch (e) {
      setTitle(sessionName(session));
      setError(`Couldn't rename: ${(e as Error).message}`);
    }
    refreshSessions();
  }

  async function remove() {
    try {
      await api.deleteSession(session.id);
      setMenu(null);
      if (location.pathname === `/sessions/${session.id}`) navigate("/new");
      refreshSessions();
    } catch (e) {
      setMenu(null);
      setError(`Couldn't delete: ${(e as Error).message}`);
    }
  }

  if (renaming) {
    return (
      <div className="history-item active">
        <input className="history-rename" autoFocus value={title} maxLength={120}
               onChange={(e) => setTitle(e.target.value)} onBlur={rename}
               onKeyDown={(e) => { if (e.key === "Enter") rename(); if (e.key === "Escape") { setTitle(sessionName(session)); setRenaming(false); } }} />
      </div>
    );
  }

  return (
    <div ref={ref} style={{ position: "relative" }}>
      <NavLink to={`/sessions/${session.id}`} title={session.title}
               className={({ isActive }) => "history-item" + (isActive ? " active" : "") + (menu ? " menu-open" : "")}>
        <span className="history-name">{sessionName(session)}</span>
        <span className="history-time">{shortDate(session.created_at)}</span>
        <span className="history-meta">
          <StatusPill status={sessionStatus(session)} plain />
          <button className="ghost menu-button" aria-label="More" onClick={(e) => {
                    e.preventDefault();
                    setConfirming(false);
                    if (menu) return setMenu(null);
                    // The menu is fixed to the window so the scrolling list can't clip it; near the bottom it opens upward.
                    const r = e.currentTarget.getBoundingClientRect();
                    const left = Math.max(8, r.right - 170);
                    setMenu(r.bottom + 140 > window.innerHeight ? { bottom: window.innerHeight - r.top + 4, left } : { top: r.bottom + 4, left });
                  }}>
            <Dots size={16} />
          </button>
        </span>
      </NavLink>
      <AnimatePresence>
        {menu && (
          <motion.div className="menu" style={{ position: "fixed", top: menu.top, bottom: menu.bottom, left: menu.left, right: "auto" }} initial={{ opacity: 0, y: -4, scale: 0.97 }} animate={{ opacity: 1, y: 0, scale: 1 }}
                      exit={{ opacity: 0, y: -4, scale: 0.97 }} transition={{ duration: 0.14 }}>
            {confirming ? (
              <>
                <div className="confirm-text">Remove this research from the app? Its files stay on disk.</div>
                <button className="danger" onClick={remove}><Trash size={14} /> Yes, delete</button>
                <button onClick={() => setConfirming(false)}>Cancel</button>
              </>
            ) : (
              <>
                <button onClick={() => { setMenu(null); setRenaming(true); }}><Pencil size={14} /> Rename</button>
                <button className="danger" disabled={session.status === "running"} title={session.status === "running" ? "Stop the research first" : undefined}
                        onClick={() => setConfirming(true)}><Trash size={14} /> Delete</button>
              </>
            )}
          </motion.div>
        )}
      </AnimatePresence>
      {error && (
        <div className="history-error" onClick={() => setError(null)} title="Dismiss">{error}</div>
      )}
    </div>
  );
}
