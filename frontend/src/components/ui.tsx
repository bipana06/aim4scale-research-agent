// Small shared pieces.
import { motion } from "framer-motion";
import { PointerEvent as ReactPointerEvent, useEffect, useState } from "react";
import { Session } from "../api";

export type Tone = "green" | "blue" | "red" | "grey" | "amber";

const TONE_OF: Record<string, Tone> = {
  ready: "green", completed: "green", running: "blue", pending: "blue", new: "blue",
  failed: "red", cancelled: "grey", skipped: "grey", stopped: "grey",
};
const LABEL_OF: Record<string, string> = {
  ready: "Ready", completed: "Done", running: "Running", pending: "Waiting", new: "Starting",
  failed: "Failed", cancelled: "Stopped", skipped: "Skipped", stopped: "Stopped",
};

/** A session's status as the user thinks of it: a stopped run shows as stopped, not ready. */
export function sessionStatus(session: Session): string {
  if (session.status === "ready" && session.last_job_status === "cancelled") return "stopped";
  return session.status;
}

/** A coloured dot and label; running ones pulse. */
export function StatusPill({ status, plain = false }: { status: string; plain?: boolean }) {
  const tone = TONE_OF[status] ?? "grey";
  return (
    <span className={`status status-${tone}` + (plain ? " plain" : "")}>
      <span className={"dot" + (status === "running" || status === "pending" || status === "new" ? " live" : "")} />
      {LABEL_OF[status] ?? status}
    </span>
  );
}

// Kept for the few places that still show a job step's state as a badge.
export function StatusBadge({ status }: { status: string }) {
  return <StatusPill status={status} />;
}

export function shortDate(iso?: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" }) + ", " +
    d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
}

/** Just the time of day, e.g. "5:21 PM" (chat messages). */
export function timeOf(iso?: string | null): string {
  return iso ? new Date(iso).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }) : "";
}

export function formatNumber(n?: number): string {
  return (n ?? 0).toLocaleString();
}

export function cellText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export function hostOf(url?: string): string {
  if (!url) return "";
  try { return new URL(url).hostname.replace(/^www\./, ""); } catch { return url; }
}

/** The name a session goes by: the user's title if they renamed it, else the country. */
export function sessionName(session: Session): string {
  return session.title && !session.title.startsWith(`${session.country} · `) ? session.title : session.country;
}

/** Fade-and-rise for blocks as they appear. */
export const rise = {
  initial: { opacity: 0, y: 8 },
  animate: { opacity: 1, y: 0 },
  exit: { opacity: 0, y: -4 },
  transition: { duration: 0.25, ease: [0.22, 1, 0.36, 1] },
};

/** A number that counts up to its value when it changes. */
export function CountUp({ value }: { value: number }) {
  return (
    <motion.span key={value} initial={{ opacity: 0.2, y: 6 }} animate={{ opacity: 1, y: 0 }}
                 transition={{ duration: 0.35, ease: [0.22, 1, 0.36, 1] }} style={{ display: "inline-block" }}>
      {formatNumber(value)}
    </motion.span>
  );
}

/** A panel width the user can drag, remembered in the browser between visits. */
export function useStoredWidth(key: string, initial: number, min: number, max: number) {
  const [width, setWidth] = useState(() => {
    const saved = Number(localStorage.getItem(key));
    return saved >= min && saved <= max ? saved : initial;
  });
  useEffect(() => { localStorage.setItem(key, String(width)); }, [key, width]);
  return [width, setWidth] as const;
}

/** A drag handle on a panel's edge. `edge` is the side it sits on: dragging away from the panel widens it.
 *  Double-click puts the default width back. */
export function Resizer({ edge, width, onChange, min, max, initial }: {
  edge: "left" | "right"; width: number; onChange: (w: number) => void; min: number; max: number; initial: number;
}) {
  function start(e: ReactPointerEvent<HTMLDivElement>) {
    e.preventDefault();
    const startX = e.clientX, startWidth = width;
    const move = (ev: PointerEvent) => {
      const delta = ev.clientX - startX;
      onChange(Math.round(Math.min(max, Math.max(min, startWidth + (edge === "right" ? delta : -delta)))));
    };
    const stop = () => {
      document.body.classList.remove("resizing");
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", stop);
    };
    document.body.classList.add("resizing");
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", stop);
  }
  return (
    <div className={`resizer resizer-${edge}`} onPointerDown={start} onDoubleClick={() => onChange(initial)}
         role="separator" aria-orientation="vertical" title="Drag to resize · double-click to reset" />
  );
}
