import { FormEvent, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, Category, CATEGORY_LABELS, Options } from "../api";
import { useSessions } from "../App";

const MODE_HELP: Record<string, string> = {
  quick: "Few searches; fastest, fewest search credits",
  standard: "Balanced (recommended)",
  comprehensive: "Most searches; broadest coverage",
};

function splitList(text: string): string[] {
  return text.split(/[\n,;]/).map((s) => s.trim()).filter(Boolean);
}

export default function NewResearch() {
  const navigate = useNavigate();
  const { refreshSessions } = useSessions();
  const [options, setOptions] = useState<Options | null>(null);
  const [country, setCountry] = useState("");
  const [sector, setSector] = useState("Livestock");
  const [categories, setCategories] = useState<Category[]>(["Organizations"]);
  const [target, setTarget] = useState(10);
  const [maxSources, setMaxSources] = useState(25);
  const [mode, setMode] = useState("standard");
  const [downloadPdfs, setDownloadPdfs] = useState(false);
  const [seedOrgs, setSeedOrgs] = useState("");
  const [instructions, setInstructions] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.options().then(setOptions).catch((e) => setError(e.message));
  }, []);

  const toggle = (category: Category) =>
    setCategories((current) => current.includes(category) ? current.filter((c) => c !== category) : [...current, category]);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!country.trim()) return setError("Enter a country.");
    if (categories.length === 0) return setError("Choose at least one research category.");
    setSubmitting(true);
    setError(null);
    try {
      const { session } = await api.createSession({
        country: country.trim(), sector, categories, target_entries: target, max_sources: maxSources,
        download_pdfs: downloadPdfs, seed_orgs: splitList(seedOrgs), instructions: instructions.trim(), mode,
      });
      refreshSessions();
      navigate(`/sessions/${session.id}`);
    } catch (e) {
      setError((e as Error).message);
      setSubmitting(false);
    }
  }

  return (
    <div className="page narrow">
      <h1>New research</h1>
      <p className="muted">
        Searches the web, reads the most relevant sources and extracts findings with a supporting quote, page and
        link for each. Nothing is invented: what the sources don't say stays empty.
      </p>
      <form className="card form" onSubmit={submit}>
        <label>
          Country
          <input list="countries" value={country} onChange={(e) => setCountry(e.target.value)}
                 placeholder="Pick a researched country or type a new one" autoFocus />
          <datalist id="countries">
            {options?.countries.map((c) => <option key={c} value={c} />)}
          </datalist>
        </label>

        <label>
          Sector
          <select value={sector} onChange={(e) => setSector(e.target.value)}>
            {(options?.sectors ?? ["Livestock"]).map((s) => <option key={s}>{s}</option>)}
          </select>
        </label>

        <fieldset>
          <legend>Research categories</legend>
          <div className="checks">
            {(options?.categories ?? (["Organizations", "Projects", "Digital"] as Category[])).map((c) => (
              <label key={c} className="check">
                <input type="checkbox" checked={categories.includes(c)} onChange={() => toggle(c)} />
                {CATEGORY_LABELS[c]}
              </label>
            ))}
          </div>
        </fieldset>

        <div className="row">
          <label>
            Target entries per category
            <input type="number" min={1} max={500} value={target} onChange={(e) => setTarget(Number(e.target.value))} />
            <span className="hint">Reading stops once this many are found</span>
          </label>
          <label>
            Search breadth
            <select value={mode} onChange={(e) => setMode(e.target.value)}>
              {(options?.modes ?? ["quick", "standard", "comprehensive"]).map((m) => <option key={m} value={m}>{m}</option>)}
            </select>
            <span className="hint">{MODE_HELP[mode]}</span>
          </label>
        </div>

        <label>
          Known organizations (optional)
          <textarea rows={2} value={seedOrgs} onChange={(e) => setSeedOrgs(e.target.value)}
                    placeholder="Comma or line separated, e.g. AVSF, Heifer International" />
          <span className="hint">Looked up directly to guide discovery (Organizations)</span>
        </label>

        <label>
          Additional instructions (optional)
          <textarea rows={3} value={instructions} onChange={(e) => setInstructions(e.target.value)}
                    placeholder="e.g. Focus on government agencies and animal health" />
          <span className="hint">Steers which sources are read first</span>
        </label>

        <details>
          <summary>Advanced</summary>
          <div className="row">
            <label>
              Max documents read per category
              <input type="number" min={1} max={200} value={maxSources} onChange={(e) => setMaxSources(Number(e.target.value))} />
              <span className="hint">Cost ceiling per run</span>
            </label>
            <label className="check standalone">
              <input type="checkbox" checked={downloadPdfs} onChange={(e) => setDownloadPdfs(e.target.checked)} />
              Keep copies of PDFs (deleted after 15 days)
            </label>
          </div>
        </details>

        {error && <div className="banner error">{error}</div>}
        <button className="primary" type="submit" disabled={submitting}>
          {submitting ? "Starting…" : "Start research"}
        </button>
      </form>
    </div>
  );
}
