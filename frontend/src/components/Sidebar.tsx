import { NavLink, useNavigate } from "react-router-dom";
import { Session } from "../api";
import { StatusBadge, shortDate } from "./ui";

export default function Sidebar({ sessions }: { sessions: Session[] }) {
  const navigate = useNavigate();
  return (
    <aside className="sidebar">
      <div className="brand">
        <strong>AIM for Scale</strong>
        <span>Country Research</span>
      </div>
      <button className="primary wide" onClick={() => navigate("/new")}>+ New research</button>
      <div className="history-title">Research history</div>
      <nav className="history">
        {sessions.length === 0 && <p className="muted small">No research yet.</p>}
        {sessions.map((s) => (
          <NavLink key={s.id} to={`/sessions/${s.id}`} className={({ isActive }) => "history-item" + (isActive ? " active" : "")}>
            <div className="history-row">
              <span className="history-country">{s.country}</span>
              <StatusBadge status={s.status} />
            </div>
            <div className="muted small">{s.categories.join(", ")}</div>
            <div className="muted small">{shortDate(s.created_at)} · {s.record_count ?? 0} rows</div>
          </NavLink>
        ))}
      </nav>
    </aside>
  );
}
