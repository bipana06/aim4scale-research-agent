import { useEffect, useState } from "react";
import { api, DocumentInfo } from "../api";
import { hostOf, shortDate } from "./ui";

export default function Documents({ sessionId, version }: { sessionId: string; version: number }) {
  const [docs, setDocs] = useState<DocumentInfo[] | null>(null);
  const [filter, setFilter] = useState<"all" | "read" | "failed" | "blocked" | "not read">("all");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.documents(sessionId).then(setDocs).catch((e) => setError(e.message));
  }, [sessionId, version]);

  if (error) return <div className="banner error" style={{ margin: 16 }}>{error}</div>;
  if (!docs) return <div className="loading-line" />;
  const shown = filter === "all" ? docs : docs.filter((d) => d.status === filter);
  const count = (s: string) => docs.filter((d) => d.status === s).length;

  return (
    <div className="documents">
      <div className="toolbar doc-filters">
        {(["all", "read", "failed", "blocked", "not read"] as const).map((f) => (
          <button key={f} className={"chip" + (filter === f ? " active" : "")} onClick={() => setFilter(f)}>
            {f[0].toUpperCase() + f.slice(1)} <span className="count">{f === "all" ? docs.length : count(f)}</span>
          </button>
        ))}
      </div>
      <div className="table-wrap">
        <table className="grid">
          <thead>
            <tr><th>Source</th><th>Status</th><th>Triage</th><th>Used for</th><th>Local copy</th></tr>
          </thead>
          <tbody>
            {shown.map((d) => (
              <tr key={d.url}>
                <td className="wide-cell">
                  <a href={d.url} target="_blank" rel="noreferrer">{d.title || hostOf(d.url)}</a>
                  <div className="muted small">{hostOf(d.url)}{d.kind ? ` · ${d.kind}` : ""}</div>
                </td>
                <td>
                  <span className={`tag ${d.kind === "registry" ? "blue" : d.status === "read" ? "green" : d.status === "failed" ? "red" : d.status === "blocked" ? "amber" : ""}`}>
                    {d.kind === "registry" ? "registry" : d.status}
                  </span>
                  {d.error && <div className="muted small">{d.error.split("\n")[0].slice(0, 140)}</div>}
                </td>
                <td className="small">
                  {d.triage_score ? `${d.triage_score}/3` : ""} {d.to_read ? "" : "(not picked)"}
                  {d.triage_reason && <div className="muted small">{d.triage_reason}</div>}
                </td>
                <td className="small">{d.categories.join(", ")}</td>
                <td className="small">
                  {d.file ? <><span className="mono">{d.file.split("/").pop()}</span><div className="muted">expires {shortDate(d.expires_at)}</div></> : ""}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {shown.length === 0 && <div className="empty">No sources {filter === "all" ? "yet" : `marked ${filter}`}.</div>}
      </div>
      <div className="sheet-foot">
        <span>{docs.length} sources considered · {count("read")} read · triage scores are 0–3</span>
        <span>Blocked sites refused automated reading; open them in your browser.</span>
      </div>
    </div>
  );
}
