import { useCallback, useEffect, useState } from "react";
import { useParams } from "react-router-dom";
import { api, Category, CATEGORY_LABELS, Job, Message, Session } from "../api";
import { useSessions } from "../App";
import Chat from "../components/Chat";
import Documents from "../components/Documents";
import JobProgress from "../components/JobProgress";
import ResultsTable from "../components/ResultsTable";
import { StatusBadge, shortDate } from "../components/ui";

const ALL: Category[] = ["Organizations", "Projects", "Digital"];
type Tab = Category | "Sources";
const POLL_MS = 2000;

export default function Workspace() {
  const { id = "" } = useParams();
  const { refreshSessions } = useSessions();
  const [session, setSession] = useState<Session | null>(null);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [job, setJob] = useState<Job | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [tab, setTab] = useState<Tab>("Organizations");
  const [version, setVersion] = useState(0); // bumped when results change, to reload tables
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const [detail, chat] = await Promise.all([api.session(id), api.messages(id)]);
      setSession(detail.session);
      setCounts(detail.counts);
      setJob(detail.latest_job);
      setMessages(chat);
      setError(null);
      return detail;
    } catch (e) {
      setError((e as Error).message);
      return null;
    }
  }, [id]);

  // Load on open, and pick the first researched category as the starting tab.
  useEffect(() => {
    setSession(null);
    setJob(null);
    load().then((detail) => {
      if (detail) setTab(detail.session.categories[0] ?? "Organizations");
    });
  }, [id, load]);

  // While a job runs, poll it; when it ends, reload everything it may have changed.
  const running = job && (job.status === "running" || job.status === "pending");
  useEffect(() => {
    if (!running || !job) return;
    const timer = setInterval(async () => {
      try {
        const next = await api.job(job.id);
        setJob(next);
        if (next.status !== "running" && next.status !== "pending") {
          await load();
          setVersion((v) => v + 1);
          refreshSessions();
        }
      } catch {
        /* keep polling; the banner shows backend errors */
      }
    }, POLL_MS);
    return () => clearInterval(timer);
  }, [running, job?.id, load, refreshSessions]);

  async function onSent(newJob: Job | null) {
    if (newJob) setJob(newJob);
    await load();
    refreshSessions();
  }

  if (error && !session) return <div className="page"><div className="banner error">{error}</div></div>;
  if (!session) return <div className="page muted">Loading…</div>;

  return (
    <div className="workspace">
      <header className="ws-header">
        <div>
          <h1>{session.title}</h1>
          <div className="muted small">
            {session.sector} · created {shortDate(session.created_at)} · <StatusBadge status={session.status} />
          </div>
        </div>
        <div className="actions">
          {running && job && (
            <button onClick={() => api.cancelJob(job.id).then(setJob)} disabled={job.cancel_requested}>
              {job.cancel_requested ? "Stopping…" : "Stop research"}
            </button>
          )}
          <a className="button primary" href={api.exportUrl(session.id)}>Export to Excel</a>
        </div>
      </header>

      <div className="ws-body">
        <section className="ws-left">
          {job && <JobProgress job={job} />}
          <Chat session={session} messages={messages} busy={!!running} onSent={onSent}
                onTablesChanged={() => { setVersion((v) => v + 1); load(); }} />
        </section>

        <section className="ws-right">
          <div className="tabs">
            {ALL.map((c) => (
              <button key={c} className={"tab" + (tab === c ? " active" : "")} onClick={() => setTab(c)}>
                {CATEGORY_LABELS[c]} <span className="count">{counts[c] ?? 0}</span>
              </button>
            ))}
            <button className={"tab" + (tab === "Sources" ? " active" : "")} onClick={() => setTab("Sources")}>
              Sources
            </button>
          </div>
          {tab === "Sources"
            ? <Documents sessionId={session.id} version={version} />
            : <ResultsTable key={tab} sessionId={session.id} category={tab} version={version}
                            researched={session.categories.includes(tab)}
                            onChange={() => api.session(id).then((d) => setCounts(d.counts))} />}
        </section>
      </div>
    </div>
  );
}
