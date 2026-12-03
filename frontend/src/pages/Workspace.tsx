import { AnimatePresence, motion } from "framer-motion";
import { CSSProperties, useCallback, useEffect, useState } from "react";
import { useParams } from "react-router-dom";
import { api, Category, CATEGORY_LABELS, Job, Message, Session } from "../api";
import { useSessions } from "../App";
import Chat from "../components/Chat";
import Documents from "../components/Documents";
import ResultsTable from "../components/ResultsTable";
import { Stop } from "../components/icons";
import { CountUp, Resizer, StatusPill, formatNumber, rise, sessionName, sessionStatus, useStoredWidth } from "../components/ui";

const ALL: Category[] = ["Organizations", "Projects", "Digital"];
type Tab = Category | "Sources";
const POLL_MS = 2000;
const RESEARCH_JOBS = new Set(["Research", "Follow-up research"]);

// Run facts under the stat cards: [counter, label]. Only those the run recorded are shown.
const FACTS: [string, string][] = [
  ["sources_discovered", "Sources found"],
  ["web_verified", "Verified"],
  ["web_requires_verification", "Need verification"],
  ["web_rejected", "Not confirmed"],
  ["registry_projects", "Registry projects"],
  ["pages_opened", "Pages opened"],
  ["documents_processed", "Documents read"],
  ["documents_cached", "Reused from cache"],
  ["documents_blocked", "Blocked by site"],
];

const isActive = (job: Job | null) => !!job && (job.status === "running" || job.status === "pending");

export default function Workspace() {
  const { id = "" } = useParams();
  const { sessions, refreshSessions } = useSessions();
  const [session, setSession] = useState<Session | null>(null);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [job, setJob] = useState<Job | null>(null);            // latest job of any kind (research or chat task)
  const [research, setResearch] = useState<Job | null>(null);  // latest research job, for the stat cards
  const [messages, setMessages] = useState<Message[]>([]);
  const [tab, setTab] = useState<Tab>("Organizations");
  const [version, setVersion] = useState(0); // bumped when results change, to reload tables
  const [error, setError] = useState<string | null>(null);
  const [agentWidth, setAgentWidth] = useStoredWidth("agent-width", 380, 300, 720);

  const load = useCallback(async () => {
    try {
      const [detail, chat, jobs] = await Promise.all([api.session(id), api.messages(id), api.jobs(id)]);
      setSession(detail.session);
      setCounts(detail.counts);
      setJob(detail.latest_job);
      setResearch(jobs.find((j) => RESEARCH_JOBS.has(j.name)) ?? null);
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
    setResearch(null);
    load().then((detail) => {
      if (detail) setTab(detail.session.categories[0] ?? "Organizations");
    });
  }, [id, load]);

  // While a job runs, poll it; when it ends, reload everything it may have changed.
  const running = isActive(job);
  useEffect(() => {
    if (!running || !job) return;
    const timer = setInterval(async () => {
      try {
        const next = await api.job(job.id);
        setJob(next);
        if (RESEARCH_JOBS.has(next.name)) setResearch(next);
        if (!isActive(next)) {
          await load();
          setVersion((v) => v + 1);
          refreshSessions();
        } else if (RESEARCH_JOBS.has(next.name)) {
          api.session(id).then((d) => setCounts(d.counts)).catch(() => {});
        }
      } catch {
        /* keep polling; the banner shows backend errors */
      }
    }, POLL_MS);
    return () => clearInterval(timer);
  }, [running, job?.id, id, load, refreshSessions]);

  async function onSent(newJob: Job | null) {
    if (newJob) setJob(newJob);
    await load();
    refreshSessions();
  }

  async function stop() {
    if (!job) return;
    const next = await api.cancelJob(job.id).catch(() => null);
    if (next) setJob(next);
  }

  if (error && !session) return <div className="page"><div className="banner error">{error}</div></div>;
  if (!session) return <div className="page"><div className="loading-line" /></div>;

  const c = research?.counters ?? {};
  // Each link that couldn't be opened, counted once (runs before this count existed: attempts).
  const failedToOpen = c.links_unopened ?? (c.pages_failed ?? 0) + (c.documents_failed ?? 0);
  const status = running ? "running" : sessionStatus(session);
  const facts = FACTS.filter(([key]) => c[key]);
  const stats = [
    { key: "Organizations" as Tab, label: "Organizations", value: counts.Organizations ?? 0, tone: "green" },
    { key: "Projects" as Tab, label: "Projects", value: counts.Projects ?? 0, tone: "blue" },
    { key: "Digital" as Tab, label: "Digital systems", value: counts.Digital ?? 0, tone: "plain" },
    { key: "Sources" as Tab, label: "Failed to open", value: failedToOpen, tone: failedToOpen ? "amber" : "plain" },
  ];

  return (
    <div className="workspace" style={{ "--agent-w": `${agentWidth}px` } as CSSProperties}>
      <motion.section className="ws-main" key={session.id} initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ duration: 0.25 }}>
        <header className="ws-header">
          <div>
            <div className="title-row">
              <h1>{sessionName(sessions.find((s) => s.id === session.id) ?? session)}</h1>
              <StatusPill status={status} />
            </div>
            <div className="ws-sub">
              {session.sector} · {session.categories.map((cat) => CATEGORY_LABELS[cat]).join(", ")}
            </div>
          </div>
          <div className="ws-actions">
            <AnimatePresence>
              {running && job && (
                <motion.button className="stop-button" onClick={stop} disabled={job.cancel_requested}
                               initial={{ opacity: 0, scale: 0.95 }} animate={{ opacity: 1, scale: 1 }} exit={{ opacity: 0, scale: 0.95 }}
                               whileTap={{ scale: 0.97 }}>
                  <Stop size={13} /> {job.cancel_requested ? "Stopping…" : RESEARCH_JOBS.has(job.name) ? "Stop research" : "Stop task"}
                </motion.button>
              )}
            </AnimatePresence>
          </div>
        </header>

        <div className="stats">
          {stats.map((s, i) => (
            <motion.button key={s.label} className={`stat ${s.tone}`} onClick={() => setTab(s.key)}
                           initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }}
                           transition={{ duration: 0.3, delay: i * 0.05, ease: [0.22, 1, 0.36, 1] }}
                           whileHover={{ y: -2 }}>
              <span className="stat-label">{s.label}</span>
              <span className="stat-value"><CountUp value={s.value} /></span>
              <span className="stat-note">
                {s.key === "Sources"
                  ? failedToOpen ? (failedToOpen === 1 ? "document" : "documents") : "every source opened"
                  : session.categories.includes(s.key as Category) ? "rows in the sheet" : "not researched yet"}
              </span>
            </motion.button>
          ))}
        </div>

        {facts.length > 0 && (
          <motion.div className="facts" {...rise}>
            {facts.map(([key, label]) => (
              <span key={key} className={"fact" + (key === "web_requires_verification" ? " red" : "")}>
                {label}<b>{formatNumber(c[key])}</b>
              </span>
            ))}
          </motion.div>
        )}

        <div className="sheet">
          <div className="tabs">
            {[...ALL, "Sources" as Tab].map((t) => (
              <button key={t} className={"tab" + (tab === t ? " active" : "")} onClick={() => setTab(t)}>
                {t === "Sources" ? "Sources" : CATEGORY_LABELS[t as Category]}
                {t !== "Sources" && <span className="count">{counts[t] ?? 0}</span>}
                {tab === t && <motion.span layoutId="tab-underline" className="tab-underline" transition={{ type: "spring", stiffness: 500, damping: 40 }} />}
              </button>
            ))}
          </div>
          <AnimatePresence mode="wait">
            <motion.div key={tab} className="sheet-body" initial={{ opacity: 0, y: 4 }} animate={{ opacity: 1, y: 0 }}
                        exit={{ opacity: 0 }} transition={{ duration: 0.15 }}>
              {tab === "Sources"
                ? <Documents sessionId={session.id} version={version} />
                : <ResultsTable sessionId={session.id} category={tab} version={version}
                                researched={session.categories.includes(tab)} exportUrl={api.exportUrl(session.id)}
                                onChange={() => api.session(id).then((d) => setCounts(d.counts))} />}
            </motion.div>
          </AnimatePresence>
        </div>
      </motion.section>

      <div className="agent-wrap">
        <Resizer edge="left" width={agentWidth} onChange={setAgentWidth} min={300} max={720} initial={380} />
        <Chat session={session} job={job} messages={messages} busy={running} onSent={onSent}
              onTablesChanged={() => { setVersion((v) => v + 1); load(); }} />
      </div>
    </div>
  );
}
