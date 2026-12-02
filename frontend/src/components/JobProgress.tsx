import { useState } from "react";
import { Job } from "../api";
import { StatusBadge, formatNumber, shortDate } from "./ui";

const ICON: Record<string, string> = { completed: "✓", running: "●", failed: "✕", cancelled: "■", skipped: "–", pending: "○" };

// Counters worth showing, in reading order: [key, label].
const COUNTERS: [string, string][] = [
  ["sources_discovered", "Sources found"],
  ["sources_to_read", "Picked to read"],
  ["registry_projects", "Registry projects"],
  ["web_candidates", "Candidates to check"],
  ["web_verified", "Verified"],
  ["web_requires_verification", "Need verification"],
  ["web_rejected", "Not confirmed (left out)"],
  ["pages_opened", "Pages opened"],
  ["documents_processed", "Documents read"],
  ["documents_cached", "Reused (cache)"],
  ["documents_duplicate", "Duplicates skipped"],
  ["documents_failed", "Failed"],
  ["documents_blocked", "Blocked by site"],
  ["documents_skipped", "Abandoned (not needed)"],
  ["llm_timeouts", "Gemini timeouts"],
  ["pdfs_downloaded", "PDFs downloaded"],
  ["entities_extracted", "Entities found"],
  ["quotes_not_found", "Quotes not found"],
  ["llm_calls", "LLM calls"],
];

export default function JobProgress({ job }: { job: Job }) {
  const [showLog, setShowLog] = useState(false);
  const c = job.counters;
  const active = job.status === "running" || job.status === "pending";
  const pages = c.pages_total ? `${formatNumber(c.pages_sent)} of ${formatNumber(c.pages_total)} pages sent` : null;
  const downloads = job.files.filter((f) => f.toLowerCase().endsWith(".pdf"));

  return (
    <div className="card job">
      <div className="job-head">
        <strong>{job.name}</strong> <StatusBadge status={job.status} />
        <span className="muted small"> started {shortDate(job.started_at || job.created_at)}</span>
      </div>

      <ol className="steps">
        {job.steps.map((s) => (
          <li key={s.key} className={`step step-${s.status}`}>
            <span className="step-icon">{ICON[s.status] ?? "○"}</span> {s.label}
          </li>
        ))}
      </ol>

      <div className="counters">
        {COUNTERS.filter(([key]) => c[key]).map(([key, label]) => (
          <div key={key} className={"counter" + (key === "documents_failed" ? " bad" : "")}>
            <span className="counter-value">{formatNumber(c[key])}</span>
            <span className="counter-label">{label}</span>
          </div>
        ))}
      </div>

      {c.tokens_total ? (
        <div className="muted small tokens">
          Tokens: {formatNumber(c.tokens_total)} total · {formatNumber(c.tokens_input)} in · {formatNumber(c.tokens_output)} out
          · {formatNumber(c.tokens_thinking)} thinking{c.tokens_triage ? ` · triage ${formatNumber(c.tokens_triage)}` : ""}
          {c.tokens_extract ? ` · reading ${formatNumber(c.tokens_extract)}` : ""}{pages ? ` · ${pages}` : ""}
        </div>
      ) : null}

      {job.error && <div className="banner error small"><strong>Job failed:</strong> {job.error.split("\n")[0]}</div>}

      {job.failures.length > 0 && (
        <details className="failures">
          <summary>{job.failures.length} document(s) or step(s) failed — the rest of the research continued</summary>
          <ul>
            {job.failures.map((f, i) => (
              <li key={i}><span className="mono small">{f.item}</span><br /><span className="muted small">{f.error.split("\n")[0]}</span></li>
            ))}
          </ul>
        </details>
      )}

      {downloads.length > 0 && (
        <details>
          <summary>{downloads.length} PDF(s) downloaded</summary>
          <ul className="mono small">{downloads.map((f) => <li key={f}>{f}</li>)}</ul>
        </details>
      )}

      <button className="link small" onClick={() => setShowLog(!showLog)}>{showLog ? "Hide" : "Show"} activity log</button>
      {showLog && <pre className="log">{job.log.join("\n")}</pre>}
      {active && <div className="muted small">Updating every 2 seconds…</div>}
    </div>
  );
}
