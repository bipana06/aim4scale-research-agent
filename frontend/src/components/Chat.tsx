import { FormEvent, useEffect, useRef, useState } from "react";
import { api, Category, CATEGORY_LABELS, Job, Message, Session } from "../api";
import { shortDate } from "./ui";

const EXAMPLES = [
  "Find more government organizations",
  "Find more livestock projects funded by development banks",
  "Search for digital advisory services for livestock farmers",
];

interface Props {
  session: Session;
  messages: Message[];
  busy: boolean;
  onSent: (job: Job | null) => void;
}

export default function Chat({ session, messages, busy, onSent }: Props) {
  const [text, setText] = useState("");
  const [category, setCategory] = useState<"all" | Category>("all");
  const [more, setMore] = useState(10);
  const [research, setResearch] = useState(true);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const end = useRef<HTMLDivElement>(null);

  // Braces matter: newer browsers return a Promise from scrollIntoView, and an effect must
  // return nothing or a cleanup function.
  useEffect(() => {
    end.current?.scrollIntoView({ block: "nearest" });
  }, [messages.length]);

  async function send(event: FormEvent) {
    event.preventDefault();
    if (!text.trim()) return;
    setSending(true);
    setError(null);
    try {
      const result = await api.sendMessage(session.id, {
        content: text.trim(), start_research: research, additional_entries: more,
        categories: category === "all" ? undefined : [category],
      });
      setText("");
      onSent(result.job);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSending(false);
    }
  }

  return (
    <div className="card chat">
      <div className="chat-title"><strong>Research chat</strong></div>
      <div className="messages">
        {messages.length === 0 && <p className="muted small">No messages yet.</p>}
        {messages.map((m) => (
          <div key={m.id} className={`message message-${m.role}`}>
            <div className="message-meta">{m.role === "user" ? "You" : m.role === "system" ? "Research" : "Assistant"} · {shortDate(m.created_at)}</div>
            <div className="message-body">{m.content}</div>
          </div>
        ))}
        <div ref={end} />
      </div>
      <form onSubmit={send} className="chat-form">
        <textarea rows={2} value={text} onChange={(e) => setText(e.target.value)} disabled={sending}
                  placeholder="e.g. Find more government organizations"
                  onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) send(e); }} />
        <div className="chat-examples">
          {EXAMPLES.map((ex) => <button type="button" key={ex} className="chip" onClick={() => setText(ex)}>{ex}</button>)}
        </div>
        <div className="chat-options">
          <label className="check">
            <input type="checkbox" checked={research} onChange={(e) => setResearch(e.target.checked)} /> Run research
          </label>
          {research && (
            <>
              <select value={category} onChange={(e) => setCategory(e.target.value as "all" | Category)}>
                <option value="all">Session categories ({session.categories.join(", ")})</option>
                {(["Organizations", "Projects", "Digital"] as Category[]).map((c) => <option key={c} value={c}>{CATEGORY_LABELS[c]}</option>)}
              </select>
              <label className="inline">find
                <input type="number" min={1} max={200} value={more} onChange={(e) => setMore(Number(e.target.value))} /> more
              </label>
            </>
          )}
          <button className="primary" type="submit" disabled={sending || !text.trim() || (research && busy)}>
            {sending ? "Sending…" : research ? "Send & research" : "Save note"}
          </button>
        </div>
        {research && busy && <div className="muted small">Research is running; you can send once it finishes (or save a note).</div>}
        {error && <div className="banner error small">{error}</div>}
        <div className="muted small">
          The message steers which new sources are read and is searched for. Existing findings are kept and not duplicated.
        </div>
      </form>
    </div>
  );
}
