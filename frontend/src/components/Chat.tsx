import { FormEvent, useEffect, useRef, useState } from "react";
import { api, CATEGORY_LABELS, Job, Message, MessageData, Session, TaskResult } from "../api";
import { shortDate } from "./ui";

// Shortcuts: each goes through the assistant like a typed message.
const EXAMPLES = [
  "Which projects end in 2025?",
  "Who funds livestock work here?",
  "What's missing from these sheets?",
  "Find more government organizations",
  "Write a short assessment of the projects",
];

const STATUS: Record<TaskResult["status"], string> = {
  verified: "Verified", requires_verification: "Requires verification", rejected: "Not confirmed",
  no_sources: "No sources found", error: "Error",
};

interface Props {
  session: Session;
  messages: Message[];
  busy: boolean;
  onSent: (job: Job | null) => void;
  onTablesChanged: () => void;
}

function host(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

function Links({ urls }: { urls: string[] }) {
  return (
    <>
      {urls.map((url) => (
        <a key={url} href={url} target="_blank" rel="noreferrer" className="source-link">{host(url)}</a>
      ))}
    </>
  );
}

export default function Chat({ session, messages, busy, onSent, onTablesChanged }: Props) {
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const [acting, setActing] = useState<number | null>(null); // message whose button was clicked
  const [error, setError] = useState<string | null>(null);
  const end = useRef<HTMLDivElement>(null);

  // Braces matter: newer browsers return a Promise from scrollIntoView, and an effect must
  // return nothing or a cleanup function.
  useEffect(() => {
    end.current?.scrollIntoView({ block: "nearest" });
  }, [messages.length, sending]);

  async function send(event?: FormEvent) {
    event?.preventDefault();
    if (!text.trim()) return;
    setSending(true);
    setError(null);
    try {
      const result = await api.sendMessage(session.id, text.trim());
      setText("");
      onSent(result.job);
    } catch (e) {
      setError((e as Error).message);
      onSent(null); // the question itself was saved; show it
    } finally {
      setSending(false);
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
          <summary className="small">Sources ({data.rows.length} {data.rows.length === 1 ? "row" : "rows"})</summary>
          {data.rows.map((row) => (
            <div key={row.id} className="small">
              <span className="muted">[{row.id}]</span> {row.name} <Links urls={row.sources} />
            </div>
          ))}
        </details>
      );
    }
    if (data.kind === "plan") {
      const plan = data.plan;
      return (
        <div className="task">
          <div className="small">
            <strong>{plan.action === "check" ? "Check" : "Find more"}</strong> · {CATEGORY_LABELS[plan.sheet]}
            {plan.names && plan.names.length > 0 && <>: {plan.names.join(", ")}</>}
            {plan.ask && <>: {plan.ask}</>}
          </div>
          <div className="muted small">Cost: {plan.estimate}</div>
          {data.state === "proposed" ? (
            <div className="task-actions">
              <button className="primary" disabled={working || busy} onClick={() => act(message, "confirm")}>
                {working ? "Starting…" : "Run it"}
              </button>
              <button disabled={working} onClick={() => act(message, "decline")}>No thanks</button>
              {busy && <span className="muted small">Wait for the running research to finish.</span>}
            </div>
          ) : (
            <div className="muted small">{data.state === "confirmed" ? "Started." : "Not run."}</div>
          )}
        </div>
      );
    }
    if (data.kind === "results") {
      return (
        <div className="task">
          {data.results.map((r) => (
            <div key={r.candidate} className={"result result-" + r.status}>
              <div><strong>{r.name}</strong> <span className="muted small">· {STATUS[r.status] ?? r.status}</span></div>
              {(r.about || r.reason) && <div className="small">{r.status === "verified" || r.status === "requires_verification" ? r.about || r.reason : r.reason}</div>}
              {r.sources.length > 0 && <div className="small"><Links urls={r.sources} /></div>}
            </div>
          ))}
          {data.already_in_sheet.length > 0 && (
            <div className="muted small">Already in the sheet: {data.already_in_sheet.join(", ")}</div>
          )}
          {data.state === "pending" ? (
            <div className="task-actions">
              <button className="primary" disabled={working} onClick={() => act(message, "add")}>
                {working ? "Adding…" : `Add to ${CATEGORY_LABELS[data.sheet]}`}
              </button>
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

  return (
    <div className="card chat">
      <div className="chat-title"><strong>Research chat</strong></div>
      <div className="messages">
        {messages.length === 0 && (
          <p className="muted small">
            Ask about the sheets, ask for a written assessment, or ask to check a name or find more.
            Anything that spends searches asks you first.
          </p>
        )}
        {messages.map((m) => (
          <div key={m.id} className={`message message-${m.role}`}>
            <div className="message-meta">
              {m.role === "user" ? "You" : m.role === "system" ? "Research" : "Assistant"} · {shortDate(m.created_at)}
            </div>
            <div className="message-body">{m.content}</div>
            {m.data && extra(m, m.data)}
          </div>
        ))}
        {sending && <div className="message message-assistant muted small">Thinking…</div>}
        <div ref={end} />
      </div>
      <form onSubmit={send} className="chat-form">
        <textarea rows={2} value={text} onChange={(e) => setText(e.target.value)} disabled={sending}
                  placeholder="e.g. Is ADB financing anything livestock related?"
                  onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } }} />
        <div className="chat-examples">
          {EXAMPLES.map((ex) => <button type="button" key={ex} className="chip" onClick={() => setText(ex)}>{ex}</button>)}
        </div>
        <div className="chat-options">
          <span className="muted small">Enter sends · Shift+Enter for a new line</span>
          <button className="primary" type="submit" disabled={sending || !text.trim()}>
            {sending ? "Thinking…" : "Send"}
          </button>
        </div>
        {error && <div className="banner error small">{error}</div>}
      </form>
    </div>
  );
}
