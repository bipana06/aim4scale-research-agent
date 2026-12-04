import { useEffect, useState } from "react";
import { api, DocumentInfo } from "../api";
import { Download } from "./icons";
import { hostOf, shortDate } from "./ui";

// done: the research has finished, so its kept PDFs (if "Keep copies of the PDFs" was on) can be downloaded.
export default function Documents({ sessionId, version, done }: { sessionId: string; version: number; done: boolean }) {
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
  const kept = docs.filter((d) => d.kept && d.file);

  return (
    <div className="documents">
      <div className="toolbar doc-filters">
        {(["all", "read", "failed", "blocked", "not read"] as const).map((f) => (
          <button key={f} className={"chip" + (filter === f ? " active" : "")} onClick={() => setFilter(f)}>
            {f[0].toUpperCase() + f.slice(1)} <span className="count">{f === "all" ? docs.length : count(f)}</span>
          </button>
        ))}
        <span className="spacer" />
        {done && kept.length > 0 && (
          <a className="button primary" href={api.pdfsZipUrl(sessionId)} download>
            <Download size={14} /> Download PDFs (.zip) <span className="count light">{kept.length}</span>
          </a>
        )}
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
                  {d.file ? <>
                    {d.kept && done
                      ? <a href={api.pdfUrl(sessionId, d.file)} download className="file-link"><Download size={12} /> Download PDF</a>
                      : <span className="mono">{d.file.split("/").pop()}</span>}
                    <div className="muted">kept until {shortDate(d.expires_at)}</div>
                  </> : ""}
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
