// "Built by NYU Africa House and NYUAD CTED" with the CTED logo, both linking to the CTED
// website (new tab). Shown in the sidebar, on the login card and at the end of the About page.
// Replace frontend/public/cted-logo.png to change the logo.
const CTED_URL = "https://www.nyucted.org";

export default function Credit({ className = "" }: { className?: string }) {
  return (
    <a className={"credit " + className} href={CTED_URL} target="_blank" rel="noopener noreferrer"
       title="Visit nyucted.org (opens in a new tab)">
      <span className="credit-label">Built by NYU Africa House and NYUAD CTED</span>
      <img className="credit-logo" src="/cted-logo.png"
           alt="CTED: Center for Technology, Economics, & Development" />
    </a>
  );
}
