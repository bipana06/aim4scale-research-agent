// The sign-in screen (one shared password). The password goes only to the backend, which
// checks it against a stored hash and answers with a session cookie.
import { motion } from "framer-motion";
import { FormEvent, useState } from "react";
import { api } from "../api";
import Contours from "../components/Contours";

export default function Login({ onSignedIn }: { onSignedIn: () => void }) {
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!password || busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.login(password);
      onSignedIn();
    } catch (e) {
      setError((e as Error).message);
      setPassword("");
      setBusy(false);
    }
  }

  return (
    <div className="login">
      <Contours />
      <motion.form className="login-card" onSubmit={submit}
                   initial={{ opacity: 0, y: 14 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.5, ease: [0.22, 1, 0.36, 1] }}>
        <img src="/aim-logo.svg" alt="AIM for Scale" className="login-logo" />
        <h1>Country research agent</h1>
        <div className="login-package">
          Enter the Password to Login, and Begin the Search!
        </div>
        <label className="field">
          <span className="field-label">Password</span>
          <input type="password" autoFocus autoComplete="current-password" value={password}
                 onChange={(e) => setPassword(e.target.value)} disabled={busy} />
        </label>
        {error && <div className="login-error" role="alert">{error}</div>}
        <motion.button className="login-button" type="submit" disabled={busy || !password} whileTap={{ scale: 0.98 }}>
          {busy ? "Signing in…" : "Sign in"}
        </motion.button>
        <div className="login-foot">Ask the team for access.</div>
      </motion.form>
    </div>
  );
}
