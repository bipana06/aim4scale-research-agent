// Typed client for the FastAPI backend (see backend/app/schemas.py and /docs).

export type Category = "Organizations" | "Projects" | "Digital";
export const CATEGORY_LABELS: Record<Category, string> = {
  Organizations: "Organizations",
  Projects: "Projects",
  Digital: "Digital Systems",
};

export interface Options {
  countries: string[];
  sectors: string[];
  categories: Category[];
  modes: string[];
  defaults: Record<string, unknown>;
}

export interface Session {
  id: string;
  title: string;
  country: string;
  sector: string;
  categories: Category[];
  params: Record<string, unknown>;
  status: "new" | "running" | "ready" | "failed";
  created_at: string;
  updated_at: string;
  record_count?: number | null;
  last_job_status?: string | null;
}

export interface Step {
  key: string;
  label: string;
  status: "pending" | "running" | "completed" | "failed" | "cancelled" | "skipped";
  started_at?: string | null;
  finished_at?: string | null;
}

export interface Job {
  id: string;
  session_id: string;
  name: string;
  status: "pending" | "running" | "completed" | "failed" | "cancelled";
  steps: Step[];
  current_step?: string | null;
  counters: Record<string, number>;
  failures: { step?: string; item: string; error: string }[];
  files: string[];
  log: string[];
  summary?: Record<string, unknown> | null;
  error?: string | null;
  cancel_requested: boolean;
  created_at: string;
  started_at?: string | null;
  finished_at?: string | null;
}

export interface Message {
  id: number;
  role: "user" | "assistant" | "system";
  content: string;
  job_id?: string | null;
  data?: MessageData | null;
  created_at: string;
}

/** A row an answer cites, with its first links. */
export interface CitedRow { id: string; category: Category; name: string; sources: string[] }

/** One name a chat task checked. */
export interface TaskResult {
  name: string;
  candidate: string;
  status: "verified" | "requires_verification" | "rejected" | "no_sources" | "error";
  reason: string;
  about: string;
  sources: string[];
}

/** What the assistant attached to a message: cited rows, a task to confirm, or a task's results. */
export type MessageData =
  | { kind: "answer"; rows: CitedRow[]; tokens?: number }
  | { kind: "note"; tokens?: number }
  | { kind: "plan"; state: "proposed" | "confirmed" | "declined"; tokens?: number;
      plan: { action: "check" | "find_more"; sheet: Category; names?: string[]; ask?: string; estimate: string } }
  | { kind: "results"; state: "pending" | "added" | "kept" | "done"; sheet: Category; results: TaskResult[];
      already_in_sheet: string[]; left_out: [string, string][]; searches: number; tokens?: number;
      table?: Record<string, number> };

export interface Evidence {
  field?: string;
  claim?: string;
  source_url?: string;
  page?: number | null;
  supporting_text?: string;
  found?: boolean;
  mentions_entity?: boolean | null;
  added_by?: string;
  origin?: string;   // "registry" when the item cites a donor registry record
  match?: string;    // how the quote was found: "exact", "across pages" or "pieces" (joined with "...")
}

export interface Row {
  id: string;
  category: Category;
  origin: "extracted" | "manual";
  values: Record<string, unknown>;
  edited: Record<string, unknown>;
  evidence: Evidence[];
  deleted: boolean;
  updated_at: string;
}

export interface Table {
  category: Category;
  columns: string[];
  read_only: string[];
  rows: Row[];
}

export interface DocumentInfo {
  url: string;
  title?: string | null;
  categories: string[];
  kind?: string | null;
  status: string;
  error?: string | null;
  to_read: boolean;
  triage_score?: string | null;
  triage_reason?: string | null;
  file?: string | null;
  size_bytes?: number | null;
  expires_at?: string | null;
  kept?: boolean;
}

export interface NewResearch {
  country: string;
  sector: string;
  categories: Category[];
  target_entries?: number;
  max_sources?: number;
  download_pdfs: boolean;
  seed_orgs: string[];
  instructions: string;
  mode: string;
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const response = await fetch(`/api${path}`, {
    method,
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 401 && !path.startsWith("/auth/")) {
    window.dispatchEvent(new Event("auth-required")); // signed out or the session expired: show the login
  }
  if (!response.ok) {
    let detail = response.statusText;
    try {
      const data = await response.json();
      detail = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
    } catch {
      /* not JSON */
    }
    throw new Error(detail || `HTTP ${response.status}`);
  }
  if (response.status === 204) return null as T;
  return response.json() as Promise<T>;
}

export interface AuthStatus { required: boolean; authenticated: boolean }

export const api = {
  authStatus: () => request<AuthStatus>("GET", "/auth/status"),
  login: (password: string) => request<AuthStatus>("POST", "/auth/login", { password }),
  logout: () => request<AuthStatus>("POST", "/auth/logout"),
  options: () => request<Options>("GET", "/options"),
  sessions: () => request<Session[]>("GET", "/sessions"),
  session: (id: string) =>
    request<{ session: Session; latest_job: Job | null; counts: Record<Category, number> }>("GET", `/sessions/${id}`),
  createSession: (body: NewResearch) =>
    request<{ session: Session; job: Job | null }>("POST", "/sessions", body),
  messages: (id: string) => request<Message[]>("GET", `/sessions/${id}/messages`),
  renameSession: (id: string, title: string) => request<Session>("PATCH", `/sessions/${id}`, { title }),
  deleteSession: (id: string) => request<null>("DELETE", `/sessions/${id}`),
  jobs: (id: string) => request<Job[]>("GET", `/sessions/${id}/jobs`),
  sendMessage: (id: string, content: string) =>
    request<{ session: Session; job: Job | null; message: Message | null }>("POST", `/sessions/${id}/messages`, { content }),
  confirmTask: (id: string, messageId: number) =>
    request<{ session: Session; job: Job | null; message: Message | null }>("POST", `/sessions/${id}/messages/${messageId}/confirm`),
  declineTask: (id: string, messageId: number) => request<Message>("POST", `/sessions/${id}/messages/${messageId}/decline`),
  addResults: (id: string, messageId: number) => request<Message>("POST", `/sessions/${id}/messages/${messageId}/add`),
  job: (id: string) => request<Job>("GET", `/jobs/${id}`),
  cancelJob: (id: string) => request<Job>("POST", `/jobs/${id}/cancel`),
  table: (id: string, category: Category, includeDeleted = false) =>
    request<Table>("GET", `/sessions/${id}/records/${category}?include_deleted=${includeDeleted}`),
  editRow: (recordId: string, values: Record<string, unknown>) => request<Row>("PATCH", `/records/${recordId}`, { values }),
  revertCell: (recordId: string, column: string) => request<Row>("POST", `/records/${recordId}/revert`, { column }),
  addRow: (id: string, category: Category, values: Record<string, unknown>, evidence: Evidence[]) =>
    request<Row>("POST", `/sessions/${id}/records/${category}`, { values, evidence }),
  addEvidence: (recordId: string, items: Evidence[]) => request<Row>("POST", `/records/${recordId}/evidence`, { items }),
  deleteRow: (recordId: string) => request<Row>("DELETE", `/records/${recordId}`),
  restoreRow: (recordId: string) => request<Row>("POST", `/records/${recordId}/restore`),
  documents: (id: string) => request<DocumentInfo[]>("GET", `/sessions/${id}/documents`),
  /** The Excel download; sheets limits it to those categories (all when omitted or all chosen). */
  pdfsZipUrl: (id: string) => `/api/sessions/${id}/pdfs.zip`,
  pdfUrl: (id: string, file: string) => `/api/sessions/${id}/pdfs/${encodeURIComponent(file.split("/").pop() ?? file)}`,
  exportUrl: (id: string, sheets?: Category[]) => {
    const query = sheets && sheets.length < 3 ? "?" + sheets.map((s) => `sheets=${s}`).join("&") : "";
    return `/api/sessions/${id}/export${query}`;
  },
};
