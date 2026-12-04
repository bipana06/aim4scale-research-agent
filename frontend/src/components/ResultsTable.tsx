import { AnimatePresence, motion } from "framer-motion";
import { FormEvent, Fragment, useEffect, useMemo, useRef, useState } from "react";
import { api, Category, CATEGORY_LABELS, Evidence, Row, Table } from "../api";
import { Chevron, Download, Plus, Search, Trash, X } from "./icons";
import { cellText, hostOf } from "./ui";

interface Props {
  sessionId: string;
  category: Category;
  version: number;
  researched: boolean;
  onChange: () => void;
}

const SHEETS: Category[] = ["Organizations", "Projects", "Digital"];

// "Export to Excel" with a choice of sheets (all by default).
function ExportMenu({ sessionId }: { sessionId: string }) {
  const [open, setOpen] = useState(false);
  const [chosen, setChosen] = useState<Category[]>(SHEETS);
  const [alignLeft, setAlignLeft] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  // Open toward whichever side has room inside the sheet (the button wraps on narrow screens).
  function openMenu() {
    const button = box.current?.getBoundingClientRect();
    const sheet = box.current?.closest(".sheet")?.getBoundingClientRect();
    setAlignLeft(!!button && !!sheet && button.right - 220 < sheet.left);
    setOpen(!open);
  }
  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent) => { if (!box.current?.contains(e.target as Node)) setOpen(false); };
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, [open]);
  const toggle = (sheet: Category) =>
    setChosen((c) => c.includes(sheet) ? c.filter((s) => s !== sheet) : SHEETS.filter((s) => c.includes(s) || s === sheet));
  return (
    <div className="export-menu" ref={box}>
      <button className="primary" onClick={openMenu} aria-expanded={open}>
        <Download size={14} /> Export to Excel <Chevron size={13} />
      </button>
      <AnimatePresence>
        {open && (
          <motion.div className={"menu export-pop" + (alignLeft ? " left" : "")} initial={{ opacity: 0, y: -4 }} animate={{ opacity: 1, y: 0 }}
                      exit={{ opacity: 0, y: -4 }} transition={{ duration: 0.12 }}>
            <div className="confirm-text">Sheets to include</div>
            {SHEETS.map((sheet) => (
              <label key={sheet} className="check small">
                <input type="checkbox" checked={chosen.includes(sheet)} onChange={() => toggle(sheet)} /> {CATEGORY_LABELS[sheet]}
              </label>
            ))}
            <a className={"button primary wide" + (chosen.length ? "" : " disabled")} onClick={() => setOpen(false)}
               href={chosen.length ? api.exportUrl(sessionId, chosen) : undefined}>
              <Download size={14} /> {chosen.length === SHEETS.length ? "Download all sheets" : "Download"}
            </a>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}

const NAME_COLUMN: Record<Category, string> = { Organizations: "Organization", Projects: "Project", Digital: "Name" };

export default function ResultsTable({ sessionId, category, version, researched, onChange }: Props) {
  const [table, setTable] = useState<Table | null>(null);
  const [showDeleted, setShowDeleted] = useState(false);
  const [search, setSearch] = useState("");
  const [editing, setEditing] = useState<{ row: string; column: string; value: string } | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [confirming, setConfirming] = useState<string | null>(null); // row id awaiting delete confirmation
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setTable(null);
    api.table(sessionId, category, showDeleted).then(setTable).catch((e) => setError(e.message));
  }, [sessionId, category, version, showDeleted]);

  const rows = useMemo(() => {
    if (!table) return [];
    const q = search.trim().toLowerCase();
    return q ? table.rows.filter((r) => Object.values(r.values).some((v) => cellText(v).toLowerCase().includes(q))) : table.rows;
  }, [table, search]);

  function replaceRow(row: Row) {
    setTable((t) => t && { ...t, rows: t.rows.map((r) => (r.id === row.id ? row : r)) });
  }

  async function act(action: () => Promise<Row>, after?: (row: Row) => void) {
    setError(null);
    try {
      const row = await action();
      after ? after(row) : replaceRow(row);
    } catch (e) {
      setError((e as Error).message);
    }
  }

  async function saveEdit() {
    if (!editing) return;
    const { row, column, value } = editing;
    setEditing(null);
    const current = table?.rows.find((r) => r.id === row);
    if (current && cellText(current.values[column]) === value) return;
    await act(() => api.editRow(row, { [column]: value }));
  }

  async function remove(row: Row) {
    setConfirming(null);
    await act(() => api.deleteRow(row.id), (r) => {
      setTable((t) => t && { ...t, rows: showDeleted ? t.rows.map((x) => (x.id === r.id ? r : x)) : t.rows.filter((x) => x.id !== r.id) });
      onChange();
    });
  }

  if (error && !table) return <div className="banner error" style={{ margin: 16 }}>{error}</div>;
  if (!table) return <div className="loading-line" />;

  const readOnly = new Set(table.read_only);
  const empty = table.rows.length === 0;

  return (
    <div className="results">
      <div className="toolbar">
        <div className="search-box">
          <Search size={15} />
          <input placeholder={`Search ${CATEGORY_LABELS[category].toLowerCase()}…`} value={search}
                 onChange={(e) => setSearch(e.target.value)} />
        </div>
        <label className="check small">
          <input type="checkbox" checked={showDeleted} onChange={(e) => setShowDeleted(e.target.checked)} /> Show deleted
        </label>
        <span className="spacer" />
        <button onClick={() => setAdding(!adding)}>{adding ? <><X size={14} /> Cancel</> : <><Plus size={14} /> Add row</>}</button>
        <ExportMenu sessionId={sessionId} />
      </div>
      {error && <div className="banner error small" style={{ margin: "0 16px 8px" }}>{error}</div>}

      <AnimatePresence>
      {adding && (
        <motion.div key="add" initial={{ height: 0, opacity: 0 }} animate={{ height: "auto", opacity: 1 }} exit={{ height: 0, opacity: 0 }}
                    style={{ overflow: "hidden" }}>
        <AddRow category={category} columns={table.columns.filter((c) => !readOnly.has(c))}
                onAdd={async (values, evidence) => {
                  await act(() => api.addRow(sessionId, category, values, evidence), (row) => {
                    setTable((t) => t && { ...t, rows: [...t.rows, row] });
                    setAdding(false);
                    onChange();
                  });
                }} />
        </motion.div>
      )}
      </AnimatePresence>

      {empty && !adding ? (
        <div className="empty">
          {researched
            ? "No entries yet. If research is running they appear when it finishes; you can also add rows by hand."
            : `${CATEGORY_LABELS[category]} weren't part of this research. Ask for them in the chat (choose "${CATEGORY_LABELS[category]}"), or add rows by hand.`}
        </div>
      ) : (
        <div className="table-wrap">
          <table className="grid">
            <thead>
              <tr>
                <th className="sticky-col">Evidence</th>
                {table.columns.map((c) => <th key={c} className={readOnly.has(c) ? "ro" : ""}>{c}</th>)}
                <th />
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <Fragment key={row.id}>
                  <tr className={(row.origin === "manual" ? "manual " : "") + (row.deleted ? "deleted" : "")}>
                    <td className="sticky-col">
                      <button className="link quotes-button" onClick={() => setOpen(open === row.id ? null : row.id)}>
                        <Chevron size={13} style={{ transform: open === row.id ? "none" : "rotate(-90deg)", transition: "transform .15s" }} />
                        {row.evidence.length} quote{row.evidence.length === 1 ? "" : "s"}
                      </button>
                      {row.evidence.some((e) => e.found === false || e.mentions_entity === false) && <span className="warn" title="Some quotes need checking">!</span>}
                    </td>
                    {table.columns.map((column) => {
                      const isEditing = editing?.row === row.id && editing.column === column;
                      const edited = column in row.edited;
                      const value = cellText(row.values[column]);
                      return (
                        <td key={column}
                            className={(readOnly.has(column) ? "ro " : "editable ") + (edited ? "edited " : "") + (value === "REQUIRES VERIFICATION" ? "requires-verification" : "")}
                            title={edited ? `Extracted value: ${cellText(row.edited[column]) || "(empty)"}` : undefined}
                            onClick={() => !readOnly.has(column) && !row.deleted && !isEditing && setEditing({ row: row.id, column, value })}>
                          {isEditing ? (
                            <textarea autoFocus value={editing.value}
                                      onFocus={(e) => e.currentTarget.setSelectionRange(e.currentTarget.value.length, e.currentTarget.value.length)} rows={Math.min(8, Math.max(2, editing.value.split("\n").length))}
                                      onChange={(e) => setEditing({ ...editing, value: e.target.value })}
                                      onBlur={saveEdit}
                                      onKeyDown={(e) => {
                                        if (e.key === "Escape") setEditing(null);
                                        if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); saveEdit(); }
                                      }} />
                          ) : (
                            <>
                              <div className="cell">{column === "Sources" || column === "Website" ? <Links text={value} /> : value}</div>
                              {edited && (
                                <button className="revert" title="Undo my edit (show the extracted value)"
                                        onClick={(e) => { e.stopPropagation(); act(() => api.revertCell(row.id, column)); }}>↺</button>
                              )}
                            </>
                          )}
                        </td>
                      );
                    })}
                    <td className={"row-actions" + (confirming === row.id ? " open" : "")}>
                      {row.deleted
                        ? <button className="small" onClick={() => act(() => api.restoreRow(row.id), (r) => { replaceRow(r); onChange(); })}>Restore</button>
                        : confirming === row.id
                          ? <span className="confirm">
                              <button className="small danger" onClick={() => remove(row)} title="You can restore it with Show deleted">Confirm delete</button>
                              <button className="small" onClick={() => setConfirming(null)}>Keep</button>
                            </span>
                          : <button className="ghost danger" title="Delete row" onClick={() => setConfirming(row.id)}><Trash size={14} /></button>}
                    </td>
                  </tr>
                  {open === row.id && (
                    <tr className="evidence-row">
                      <td colSpan={table.columns.length + 2}>
                        <EvidenceList items={row.evidence} onAdd={(item) => act(() => api.addEvidence(row.id, [item]))} />
                      </td>
                    </tr>
                  )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="sheet-foot">
        <span>
          {search ? `${rows.length} of ${table.rows.length} rows` : `${table.rows.length} rows`} · Click a cell to edit (Enter saves, Esc cancels).
          Your edits survive a re-run.
        </span>
        <span className="legend">
          <span><span className="swatch edited" />Edited by you</span>
          <span><span className="swatch manual" />Added by you</span>
          <span><span className="swatch verify" />Requires verification</span>
        </span>
      </div>
    </div>
  );
}

function Links({ text }: { text: string }) {
  const parts = text.split(/(https?:\/\/[^\s]+)/g);
  return <>{parts.map((p, i) => p.startsWith("http") ? <a key={i} href={p} target="_blank" rel="noreferrer" onClick={(e) => e.stopPropagation()}>{hostOf(p)}</a> : p)}</>;
}

function EvidenceList({ items, onAdd }: { items: Evidence[]; onAdd: (item: Evidence) => void }) {
  const [url, setUrl] = useState("");
  const [quote, setQuote] = useState("");
  const [page, setPage] = useState("");

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!url.trim()) return;
    onAdd({ source_url: url.trim(), supporting_text: quote.trim(), page: page ? Number(page) : null, claim: "" });
    setUrl(""); setQuote(""); setPage("");
  }

  return (
    <div className="evidence">
      {items.length === 0 && <p className="muted small">No supporting quotes.</p>}
      {items.map((e, i) => (
        <div key={i} className="quote">
          <div className="quote-meta">
            {e.field && <span className="tag">{e.field}</span>}
            {e.found === false && <span className="tag red">quote not found in source</span>}
            {e.match === "pieces" && <span className="tag" title={'The quote joins passages with "..."; each piece was found in the source'}>joined passages</span>}
            {e.mentions_entity === false && <span className="tag amber">may not be about this entry</span>}
            {e.added_by === "user" && <span className="tag blue">added by you</span>}
            {e.origin === "registry" && <span className="tag green" title="Published record from a donor registry API, not a document quote">registry record</span>}
            {e.source_url && <a href={e.source_url} target="_blank" rel="noreferrer">{hostOf(e.source_url)}</a>}
            {e.page ? <span className="muted"> · page {e.page}</span> : null}
          </div>
          {e.claim && <div className="claim">{e.claim}</div>}
          {e.supporting_text && <blockquote>{e.supporting_text}</blockquote>}
        </div>
      ))}
      <form className="add-evidence" onSubmit={submit}>
        <input placeholder="Source URL" value={url} onChange={(e) => setUrl(e.target.value)} />
        <input placeholder="Quote (optional)" value={quote} onChange={(e) => setQuote(e.target.value)} />
        <input placeholder="Page" value={page} onChange={(e) => setPage(e.target.value.replace(/\D/g, ""))} className="page-input" />
        <button type="submit" disabled={!url.trim()}>Add evidence</button>
      </form>
    </div>
  );
}

function AddRow({ category, columns, onAdd }: { category: Category; columns: string[]; onAdd: (values: Record<string, string>, evidence: Evidence[]) => void }) {
  const nameColumn = NAME_COLUMN[category];
  const fields = [nameColumn, ...columns.filter((c) => c !== nameColumn).slice(0, 5)];
  const [values, setValues] = useState<Record<string, string>>({});
  const [url, setUrl] = useState("");
  const [quote, setQuote] = useState("");

  function submit(event: FormEvent) {
    event.preventDefault();
    const clean = Object.fromEntries(Object.entries(values).filter(([, v]) => v.trim()));
    onAdd(clean, url.trim() ? [{ source_url: url.trim(), supporting_text: quote.trim() }] : []);
  }

  return (
    <form className="card add-row" onSubmit={submit}>
      <strong>Add a row by hand</strong>
      <div className="add-grid">
        {fields.map((f) => (
          <label key={f}>{f}{f === nameColumn ? " *" : ""}
            <input value={values[f] ?? ""} onChange={(e) => setValues({ ...values, [f]: e.target.value })} required={f === nameColumn} />
          </label>
        ))}
        <label>Source URL (recommended)<input value={url} onChange={(e) => setUrl(e.target.value)} /></label>
        <label>Supporting quote<input value={quote} onChange={(e) => setQuote(e.target.value)} /></label>
      </div>
      <p className="muted small">Other columns can be filled in the table afterwards. Rows without a source are listed under Needs review.</p>
      <button className="primary" type="submit">Add row</button>
    </form>
  );
}
