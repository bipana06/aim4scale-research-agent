import { AnimatePresence, motion } from "framer-motion";
import { FormEvent, useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, Category, CATEGORY_LABELS, Options } from "../api";
import { useSessions } from "../App";
import Contours from "../components/Contours";
import { Check, Chevron } from "../components/icons";
import { rise } from "../components/ui";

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
  const [mode, setMode] = useState("standard");
  const [downloadPdfs, setDownloadPdfs] = useState(false);
  const [seedOrgs, setSeedOrgs] = useState("");
  const [instructions, setInstructions] = useState("");
  const [advanced, setAdvanced] = useState(false);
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
        country: country.trim(), sector, categories,
        download_pdfs: downloadPdfs, seed_orgs: splitList(seedOrgs), instructions: instructions.trim(), mode,
      });
      refreshSessions();
      navigate(`/sessions/${session.id}`);
    } catch (e) {
      setError((e as Error).message);
      setSubmitting(false);
    }
  }

  const allCategories = options?.categories ?? (["Organizations", "Projects", "Digital"] as Category[]);
  const modes = options?.modes ?? ["quick", "standard", "comprehensive"];

  return (
    <div className="page">
      <header className="hero">
        <Contours layout="corner" />
        <motion.div className="page-inner" {...rise}>
          <h1>New research</h1>
          <p className="lede">
            Searches the web, reads the most relevant sources and extracts findings with a supporting quote, page and
            link for each. Nothing is invented: what the sources don't say stays empty or is marked for verification.{" "}
            <Link to="/about" className="inline-link">How it works</Link>
          </p>
        </motion.div>
      </header>
      <motion.div className="page-inner" {...rise}>
        <form className="card form" onSubmit={submit}>
          <div className="row">
            <label className="field">
              <span className="field-label">Country</span>
              <input list="countries" value={country} onChange={(e) => setCountry(e.target.value)}
                     placeholder="Pick a researched country or type a new one" autoFocus />
              <datalist id="countries">
                {options?.countries.map((c) => <option key={c} value={c} />)}
              </datalist>
            </label>
            <label className="field">
              <span className="field-label">Sector</span>
              <select value={sector} onChange={(e) => setSector(e.target.value)}>
                {(options?.sectors ?? ["Livestock"]).map((s) => <option key={s}>{s}</option>)}
              </select>
            </label>
          </div>

          <div className="field">
            <span className="field-label">Research categories</span>
            <div className="toggles">
              {allCategories.map((c) => {
                const on = categories.includes(c);
                return (
                  <motion.button type="button" key={c} className={"toggle" + (on ? " on" : "")} onClick={() => toggle(c)}
                                 whileTap={{ scale: 0.96 }} layout>
                    <AnimatePresence initial={false}>
                      {on && (
                        <motion.span initial={{ width: 0, opacity: 0 }} animate={{ width: "auto", opacity: 1 }}
                                     exit={{ width: 0, opacity: 0 }} style={{ display: "inline-flex", overflow: "hidden" }}>
                          <Check size={13} strokeWidth={2.5} />
                        </motion.span>
                      )}
                    </AnimatePresence>
                    {CATEGORY_LABELS[c]}
                  </motion.button>
                );
              })}
            </div>
          </div>

          <div className="field">
              <span className="field-label">Search breadth</span>
              <div className="segmented">
                {modes.map((m) => (
                  <button type="button" key={m} className={mode === m ? "on" : ""} onClick={() => setMode(m)}>
                    {mode === m && <motion.span layoutId="seg-bg" className="seg-bg" transition={{ type: "spring", stiffness: 500, damping: 38 }} />}
                    <span className="seg-label">{m[0].toUpperCase() + m.slice(1)}</span>
                  </button>
                ))}
              </div>
              <span className="hint">{MODE_HELP[mode]}</span>
          </div>

          <label className="field">
            <span className="field-label">Known organizations <span className="hint">optional</span></span>
            <textarea rows={2} value={seedOrgs} onChange={(e) => setSeedOrgs(e.target.value)}
                      placeholder="Comma or line separated, e.g. AVSF, Heifer International" />
            <span className="hint">Looked up directly to guide discovery (Organizations)</span>
          </label>

          <label className="field">
            <span className="field-label">Additional instructions <span className="hint">optional</span></span>
            <textarea rows={3} value={instructions} onChange={(e) => setInstructions(e.target.value)}
                      placeholder="e.g. Focus on government agencies and animal health" />
            <span className="hint">Steers which sources are read first</span>
          </label>

          <button type="button" className={"ghost advanced-toggle steps-toggle" + (advanced ? " open" : "")}
                  onClick={() => setAdvanced(!advanced)}>
            Advanced <Chevron size={14} />
          </button>
          <AnimatePresence initial={false}>
            {advanced && (
              <motion.div className="advanced" initial={{ height: 0, opacity: 0 }} animate={{ height: "auto", opacity: 1 }}
                          exit={{ height: 0, opacity: 0 }} transition={{ duration: 0.22 }}>
                <label className="check">
                  <input type="checkbox" checked={downloadPdfs} onChange={(e) => setDownloadPdfs(e.target.checked)} />
                  Keep copies of the PDFs the rows cite (deleted after 15 days)
                </label>
              </motion.div>
            )}
          </AnimatePresence>

          <AnimatePresence>
            {error && <motion.div className="banner error" {...rise}>{error}</motion.div>}
          </AnimatePresence>
          <motion.button className="primary submit" type="submit" disabled={submitting} whileTap={{ scale: 0.98 }}>
            {submitting ? "Starting…" : "Start research"}
          </motion.button>
        </form>
      </motion.div>
    </div>
  );
}
