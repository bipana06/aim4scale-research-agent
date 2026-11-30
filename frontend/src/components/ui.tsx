// Small shared pieces.

export function StatusBadge({ status }: { status: string }) {
  const label: Record<string, string> = { new: "new", running: "running", ready: "ready", failed: "failed",
    completed: "done", pending: "waiting", cancelled: "stopped", skipped: "skipped" };
  return <span className={`badge badge-${status}`}>{label[status] ?? status}</span>;
}

export function shortDate(iso?: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" }) +
    " " + d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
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
