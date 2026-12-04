// The right-hand "Research agent" panel: the latest job's work status, then the research chat.
import { AnimatePresence, motion } from "framer-motion";
import { FormEvent, useEffect, useRef, useState } from "react";
import { api, CATEGORY_LABELS, Job, Message, MessageData, Session, TaskResult } from "../api";
import { Chevron, External, Send } from "./icons";

// The agent's icon; replace frontend/public/agent-icon.png to change it.
const AgentIcon = () => <img className="agent-icon" src="/agent-icon.png" alt="" />;
import JobProgress from "./JobProgress";
import { hostOf, timeOf } from "./ui";

// Shortcuts: each goes through the assistant like a typed message.
function suggestions(session: Session): string[] {
  return [
    "Which projects end in 2025?",
    `Who funds ${session.sector.toLowerCase()} work here?`,
    "What's missing from these sheets?",
    "Find more government organizations",
    "Write a short assessment of the projects",
  ];
}

const STATUS: Record<TaskResult["status"], [string, string]> = {
  verified: ["Verified", "green"], requires_verification: ["Requires verification", "red"],
  rejected: ["Not confirmed", ""], no_sources: ["No sources found", ""], error: ["Error", "red"],
};

interface Props {
  session: Session;
  job: Job | null;
  messages: Message[];
  busy: boolean;
  onSent: (job: Job | null) => Promise<void> | void;
  onTablesChanged: () => void;
}

function Links({ urls }: { urls: string[] }) {
  return (
    <>
      {urls.map((url) => (
        <a key={url} href={url} target="_blank" rel="noreferrer" className="source-link">{hostOf(url)}<External size={10} /></a>
      ))}
    </>
  );
}

// Only a job that failed outright is shown in red ("Research failed: TimeoutError: ..."); a finished
// run that mentions a few failed documents is not.
const JOB_FAILED = /^[^.]{0,120}? failed: [A-Za-z_.]+:/;

const appear = { initial: { opacity: 0, y: 8 }, animate: { opacity: 1, y: 0 }, transition: { duration: 0.22, ease: [0.22, 1, 0.36, 1] } };

export default function Chat({ session, job, messages, busy, onSent, onTablesChanged }: Props) {
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const [pending, setPending] = useState<string | null>(null); // the question shown while it's being answered
  const [acting, setActing] = useState<number | null>(null); // message whose button was clicked
  const [error, setError] = useState<string | null>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    const el = scroller.current;
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  }, [messages.length, sending]);

  // Grow the box with its text, up to the CSS max height.
  useEffect(() => {
    const el = input.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight + 2}px`;
  }, [text]);

  async function send(event?: FormEvent, content = text) {
    event?.preventDefault();
    const question = content.trim();
    if (!question || sending) return;
    setSending(true);
    setPending(question);
    setText("");
    setError(null);
    try {
      const result = await api.sendMessage(session.id, question);
      await onSent(result.job);
    } catch (e) {
      setError((e as Error).message);
      await onSent(null); // the question itself was saved; show it
    } finally {
      setSending(false);
      setPending(null);
    }
  }

  async function act(message: Message, what: "confirm" | "decline" | "add") {
    setActing(message.id);
    setError(null);
    try {
      if (what === "confirm") {
        const result = await api.confirmTask(session.id, message.id);
        onSent(result.job);
      } else if (what === "decline") {
        await api.declineTask(session.id, message.id);
        onSent(null);
      } else {
        await api.addResults(session.id, message.id);
        onSent(null);
        onTablesChanged();
      }
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setActing(null);
    }
  }

  function extra(message: Message, data: MessageData) {
    const working = acting === message.id;
    if (data.kind === "answer" && data.rows.length > 0) {
      return (
        <details className="cited">
          <summary>Sources · {data.rows.length} {data.rows.length === 1 ? "row" : "rows"} <Chevron size={12} /></summary>
          {data.rows.map((row) => (
            <div key={row.id} className="cited-row">
              <span className="muted">{row.id}</span> {row.name} <Links urls={row.sources} />
            </div>
          ))}
        </details>
      );
    }
    if (data.kind === "plan") {
      const plan = data.plan;
      return (
        <div className="task">
          <div className="task-title">
            <strong>{plan.action === "check" ? "Check" : "Find more"}</strong> · {CATEGORY_LABELS[plan.sheet]}
            {plan.names && plan.names.length > 0 && <>: {plan.names.join(", ")}</>}
            {plan.ask && <>: {plan.ask}</>}
          </div>
          <div className="task-cost">Cost: {plan.estimate}</div>
          {data.state === "proposed" ? (
            <div className="task-actions">
              <motion.button whileTap={{ scale: 0.97 }} className="primary" disabled={working || busy} onClick={() => act(message, "confirm")}>
                {working ? "Starting…" : "Run it"}
              </motion.button>
              <button disabled={working} onClick={() => act(message, "decline")}>No thanks</button>
              {busy && <span className="muted small">Wait for the running job to finish.</span>}
            </div>
          ) : (
            <div className="muted small">{data.state === "confirmed" ? "Started — see Work status above." : "Not run."}</div>
          )}
        </div>
      );
    }
    if (data.kind === "results") {
      return (
        <div className="task">
          {data.results.map((r) => {
            const [label, tone] = STATUS[r.status] ?? [r.status, ""];
            const found = r.status === "verified" || r.status === "requires_verification";
            return (
              <div key={r.candidate} className={"result result-" + r.status}>
                <div><strong>{r.name}</strong> <span className={"tag " + tone}>{label}</span></div>
                {(r.about || r.reason) && <div className="muted">{found ? r.about || r.reason : r.reason}</div>}
                {r.sources.length > 0 && <div><Links urls={r.sources} /></div>}
              </div>
            );
          })}
          {data.already_in_sheet.length > 0 && (
            <div className="muted small">Already in the sheet: {data.already_in_sheet.join(", ")}</div>
          )}
          {data.state === "pending" ? (
            <div className="task-actions">
              <motion.button whileTap={{ scale: 0.97 }} className="primary" disabled={working} onClick={() => act(message, "add")}>
                {working ? "Adding…" : `Add to ${CATEGORY_LABELS[data.sheet]}`}
              </motion.button>
              <button disabled={working} onClick={() => act(message, "decline")}>Keep in chat only</button>
            </div>
          ) : data.state === "added" ? (
            <div className="muted small">Added to {CATEGORY_LABELS[data.sheet]}.</div>
          ) : data.state === "kept" ? (
            <div className="muted small">Kept in the chat only.</div>
          ) : null}
        </div>
      );
    }
    return null;
  }

  function render(m: Message) {
    if (m.role === "user") {
      return (
        <motion.div key={m.id} className="user-turn" {...appear}>
          <div className="bubble-user">{m.content}</div>
          <div className="msg-time">{timeOf(m.created_at)}</div>
        </motion.div>
      );
    }
    if (m.role === "system") {
      return (
        <motion.div key={m.id} className={"notice" + (JOB_FAILED.test(m.content) ? " bad" : "")} {...appear}>
          {m.content}
        </motion.div>
      );
    }
    return (
      <motion.div key={m.id} className="msg-assistant" {...appear}>
        <div className="msg-icon"><AgentIcon /></div>
        <div>
          <div className="msg-body">{m.content}</div>
          {m.data && extra(m, m.data)}
          <div className="msg-time">{timeOf(m.created_at)}</div>
        </div>
      </motion.div>
    );
  }

  return (
    <aside className="agent">
      <div className="agent-head">
        <div className="agent-mark"><AgentIcon /></div>
        <div>
          <strong>Ask Agent</strong>
          <div className="muted small">Ask about the sheets, check a name or find more</div>
        </div>
      </div>

      {job && <div className="agent-top"><JobProgress key={job.id} job={job} /></div>}
      <div className="agent-scroll" ref={scroller}>
        <div className="thread">
          {messages.length === 0 && !pending && (
            <div className="notice">
              Answers come from this research's sheets, with the rows they rely on. Anything that spends searches is
              proposed first and runs only when you confirm.
            </div>
          )}
          {messages.map(render)}
          <AnimatePresence>
            {pending && (
              <motion.div key="pending" className="user-turn" {...appear} exit={{ opacity: 0 }}>
                <div className="bubble-user">{pending}</div>
              </motion.div>
            )}
            {sending && (
              <motion.div key="typing" className="msg-assistant" {...appear} exit={{ opacity: 0 }}>
                <div className="msg-icon"><AgentIcon /></div>
                <div className="typing">
                  {[0, 1, 2].map((i) => (
                    <motion.span key={i} animate={{ y: [0, -4, 0], opacity: [0.4, 1, 0.4] }}
                                 transition={{ duration: 0.9, repeat: Infinity, delay: i * 0.15 }} />
                  ))}
                </div>
              </motion.div>
            )}
          </AnimatePresence>
        </div>
      </div>

      <form onSubmit={send} className="composer">
        {messages.length < 4 && (
          <div className="suggestions">
            {suggestions(session).map((s) => (
              <motion.button whileHover={{ y: -1 }} whileTap={{ scale: 0.97 }} type="button" key={s} className="chip"
                             disabled={sending} onClick={() => send(undefined, s)}>{s}</motion.button>
            ))}
          </div>
        )}
        <AnimatePresence>
          {error && <motion.div className="banner error small" {...appear} exit={{ opacity: 0 }}>{error}</motion.div>}
        </AnimatePresence>
        <div className="input-row">
          <textarea ref={input} rows={1} value={text} onChange={(e) => setText(e.target.value)} disabled={sending}
                    placeholder={`Ask about ${session.country}…`}
                    onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } }} />
          <motion.button whileTap={{ scale: 0.92 }} className="primary send" type="submit" disabled={sending || !text.trim()}
                         aria-label="Send">
            <Send size={17} />
          </motion.button>
        </div>
      </form>
    </aside>
  );
}
