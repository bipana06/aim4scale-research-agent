// "About this agent": a short guide for the people who use the app (not developers).
import { motion } from "framer-motion";
import { Link } from "react-router-dom";
import Contours from "../components/Contours";
import Credit from "../components/Credit";
import { rise } from "../components/ui";

const SHEETS = [
  ["Organizations", "Who works on the sector in the country, what they do, and in-country contacts."],
  ["Projects", "Recent and ongoing projects, with funders, implementers, dates, financing and locations."],
  ["Digital systems", "Apps, hotlines, information systems, registries, databases and digital finance tools."],
];

const STEPS = [
  ["Searches", "It searches the web and public donor project databases for the country and sector."],
  ["Reads", "It opens the most relevant pages and reports, including PDFs."],
  ["Checks", "Each finding is kept only if a source supports it, with the exact quote and a link."],
  ["Builds the sheets", "Findings are combined into the three sheets, ready to review, edit and export."],
];

const LABELS = [
  ["green", "Verified", "A source clearly supports it, and the quote was found on the page."],
  ["red", "Requires verification", "Probably relevant, but not fully confirmed. Shown in red; please check these."],
  ["", "Left out", "Anything the sources don't support isn't added. Empty cells mean the information wasn't found."],
];

const TIPS = [
  "A first run for a country takes about 10–15 minutes. Later runs for the same country are faster, because they reuse what was already read.",
  "Quick search is the fastest; Comprehensive looks wider but takes longer.",
  "If you already know some organizations, list them on the New research page. They're checked first.",
  "Use Additional instructions to steer the search, for example \"focus on government agencies\".",
  "Open a row to see the quotes and links behind it before relying on it.",
  "Your edits are kept, even if the research is run again.",
];

export default function About() {
  return (
    <div className="page">
      <header className="hero">
        <Contours layout="corner" />
        <motion.div className="page-inner" {...rise}>
          <h1>About this agent</h1>
          <p className="lede">
            The Country Research Agent helps with country assessments. Give it a country and a sector, and it gathers
            what public sources say into three sheets. Every entry links to where it came from, so you can check it.
          </p>
          <p className="hero-tag">
            Part of AIM for Scale's{" "}
            <a href="https://aimforscale.org/innovation-packages/livestock_productivity/" target="_blank" rel="noreferrer">Integrated Solutions for Livestock Productivity</a>{" "}
            innovation package.
          </p>
        </motion.div>
      </header>
      <motion.div className="page-inner about" {...rise}>

        <section>
          <h2>What you get</h2>
          <div className="about-grid">
            {SHEETS.map(([name, text]) => (
              <div key={name} className="card about-card"><strong>{name}</strong><p>{text}</p></div>
            ))}
          </div>
        </section>

        <section>
          <h2>How it works</h2>
          <ol className="about-steps">
            {STEPS.map(([name, text], i) => (
              <li key={name}><span className="about-num">{i + 1}</span><div><strong>{name}</strong><p>{text}</p></div></li>
            ))}
          </ol>
        </section>

        <section>
          <h2>What the labels mean</h2>
          <div className="card about-labels">
            {LABELS.map(([tone, name, text]) => (
              <div key={name}><span className={"tag " + tone}>{name}</span><p>{text}</p></div>
            ))}
          </div>
          <p className="about-note">
            The agent never makes things up. It can still miss things, and public sources can be out of date, so
            treat the sheets as a well-sourced starting point and review them before sharing.
          </p>
        </section>

        <section>
          <h2>Working with the results</h2>
          <ul className="about-list">
            <li><strong>Edit</strong> any cell by clicking it. You can also add rows, or delete them (deleted rows can be restored).</li>
            <li><strong>Sources</strong> lists every page and document the research used, and those it couldn't open.</li>
            <li><strong>Ask Agent</strong> answers questions about the sheets, like "Which projects end in 2025?", and can write short summaries. It can also check a name or look for more entries; it always asks before doing that, since it takes extra searches.</li>
            <li><strong>Export to Excel</strong> downloads all sheets or just the ones you choose, including your edits.</li>
            <li><strong>PDF copies</strong>: tick "Keep copies of the PDFs the rows cite" under Advanced when you start
              research. Once it finishes, the <strong>Sources</strong> tab of the research table (center panel) has a
              <strong> Download PDFs (.zip)</strong> button, and a download link next to each PDF. Copies are kept for 15 days.</li>
            <li><strong>Stop research</strong> ends a run early. What was already found is kept.</li>
          </ul>
        </section>

        <section>
          <h2>Tips</h2>
          <ul className="about-list">{TIPS.map((t) => <li key={t}>{t}</li>)}</ul>
        </section>

        <Link to="/new" className="button primary">Start new research</Link>
        <Credit className="on-about" />
      </motion.div>
    </div>
  );
}
