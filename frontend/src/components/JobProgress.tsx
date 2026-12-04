// The "Work status" card in the agent panel: what the latest job is doing, its steps, failures and log.
// Token counts are logged to the backend terminal only.
import { AnimatePresence, motion } from "framer-motion";
import { useState } from "react";
import { Job } from "../api";
import { Check, Chevron, X } from "./icons";
import { formatNumber, timeOf } from "./ui";

const DONE = new Set(["completed", "skipped"]);

// Run details shown under "Run details": [counter, label]. Only those the job recorded are listed.
const FACTS: [string, string][] = [
  ["sources_discovered", "Sources found"],
  ["web_verified", "Verified"],
  ["web_requires_verification", "Need verification"],
  ["web_rejected", "Not confirmed"],
  ["web_rechecked", "Searched again for the country"],
  ["registry_projects", "Registry projects"],
  ["pages_opened", "Pages opened"],
  ["documents_processed", "Documents read"],
  ["documents_cached", "Reused from cache"],
  ["documents_blocked", "Blocked by site"],
];

function title(job: Job): { text: string; tone: string } {
  if (job.status === "running" || job.status === "pending") {
    const step = job.steps.find((s) => s.status === "running");
    return { text: job.cancel_requested ? "Stopping…" : step?.label ?? `${job.name}…`, tone: "running" };
  }
  if (job.status === "failed") return { text: `${job.name} failed`, tone: "failed" };
  if (job.status === "cancelled") return { text: `${job.name} stopped`, tone: "stopped" };
  return { text: `${job.name} complete`, tone: "" };
}

export default function JobProgress({ job }: { job: Job }) {
  const active = job.status === "running" || job.status === "pending";
  const [showSteps, setShowSteps] = useState(active);
  const [showLog, setShowLog] = useState(false);
  const [showFailures, setShowFailures] = useState(false);
  const [showFacts, setShowFacts] = useState(false);
  const facts = FACTS.filter(([key]) => job.counters[key]);
  const done = job.steps.filter((s) => DONE.has(s.status)).length;
  const total = job.steps.length || 1;
  const head = title(job);
  const downloads = job.files.filter((f) => f.toLowerCase().endsWith(".pdf"));

  return (
    <motion.div className="work" layout initial={{ opacity: 0, y: 6 }} animate={{ opacity: 1, y: 0 }}>
      <div className="work-label">Work status · {job.name}</div>
      <div className={"work-title " + head.tone}>
        <AnimatePresence mode="wait">
          <motion.span key={head.text} initial={{ opacity: 0, y: 4 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -4 }}
                       transition={{ duration: 0.18 }}>
            {head.text}
          </motion.span>
        </AnimatePresence>
      </div>

      <div className="progress">
        <div className="bar">
          <motion.div className={"bar-fill" + (active ? " running" : "")} initial={false}
                      animate={{ width: `${Math.max(4, (done / total) * 100)}%` }} transition={{ duration: 0.5, ease: "easeOut" }} />
        </div>
        <span className="progress-count">{done}/{job.steps.length}</span>
      </div>

      <button className={"steps-toggle" + (showSteps ? " open" : "")} onClick={() => setShowSteps(!showSteps)}>
        All steps <Chevron size={14} />
      </button>
      <AnimatePresence initial={false}>
        {showSteps && (
          <motion.ol className="steps" initial={{ height: 0, opacity: 0 }} animate={{ height: "auto", opacity: 1 }}
                     exit={{ height: 0, opacity: 0 }} transition={{ duration: 0.22 }}>
            {job.steps.map((s) => (
              <li key={s.key} className={`step step-${s.status}`}>
                <span className="step-icon">
                  {s.status === "completed" && <Check size={10} strokeWidth={3} />}
                  {s.status === "failed" && <X size={10} strokeWidth={3} />}
                </span>
                {s.label}
              </li>
            ))}
          </motion.ol>
        )}
      </AnimatePresence>

      {job.error && <div className="banner error small"><strong>Failed:</strong> {job.error.split("\n")[0]}</div>}

      <div className="work-links">
        {job.failures.length > 0 && (
          <button className="link small danger" onClick={() => setShowFailures(!showFailures)}>
            {job.failures.length} failed {showFailures ? "▴" : "▾"}
          </button>
        )}
        {facts.length > 0 && (
          <button className="link small" onClick={() => setShowFacts(!showFacts)}>{showFacts ? "Hide" : "Show"} run details</button>
        )}
        {job.log.length > 0 && (
          <button className="link small" onClick={() => setShowLog(!showLog)}>{showLog ? "Hide" : "Show"} activity log</button>
        )}
      </div>
      <AnimatePresence initial={false}>
        {showFailures && (
          <motion.ul className="failures-list" initial={{ height: 0, opacity: 0 }} animate={{ height: "auto", opacity: 1 }}
                     exit={{ height: 0, opacity: 0 }}>
            <li className="muted small">The rest of the research continued without these.</li>
            {job.failures.map((f, i) => (
              <li key={i}><span className="mono small">{f.item}</span><br /><span className="muted small">{f.error.split("\n")[0]}</span></li>
            ))}
          </motion.ul>
        )}
        {showFacts && (
          <motion.dl className="run-facts" initial={{ height: 0, opacity: 0 }} animate={{ height: "auto", opacity: 1 }}
                     exit={{ height: 0, opacity: 0 }}>
            {facts.map(([key, label]) => (
              <div key={key} className={key === "web_requires_verification" ? "red" : ""}>
                <dt>{label}</dt><dd>{formatNumber(job.counters[key])}</dd>
              </div>
            ))}
          </motion.dl>
        )}
        {showLog && (
          <motion.pre className="log" initial={{ height: 0, opacity: 0 }} animate={{ height: "auto", opacity: 1 }}
                      exit={{ height: 0, opacity: 0 }}>
            {job.log.join("\n")}
          </motion.pre>
        )}
      </AnimatePresence>
      {downloads.length > 0 && (
        <details className="small downloads">
          <summary>{downloads.length} PDF{downloads.length === 1 ? "" : "s"} kept</summary>
          <ul className="mono">{downloads.map((f) => <li key={f}>{f.split("/").pop()}</li>)}</ul>
        </details>
      )}

      <div className="work-foot">
        <span>Started {timeOf(job.started_at || job.created_at)}</span>
        <span>{active ? "Live" : job.finished_at ? `Ended ${timeOf(job.finished_at)}` : ""}</span>
      </div>
      {job.counters.llm_timeouts ? <div className="muted small">{formatNumber(job.counters.llm_timeouts)} Gemini timeouts</div> : null}
    </motion.div>
  );
}
