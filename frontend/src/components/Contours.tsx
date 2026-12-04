// Slowly drifting contour lines, like a topographic map: a nod to land and pasture.
// Purely decorative; the motion stops for people who ask their device to reduce motion.
import { useMemo } from "react";

interface Hill { x: number; y: number; rings: number; step: number; seed: number }

// Rings around a hill: circles bent by a few gentle waves, so they look like terrain.
function rings({ x, y, rings: count, step, seed }: Hill): string[] {
  const paths: string[] = [];
  for (let k = 1; k <= count; k++) {
    const r = k * step;
    const points: string[] = [];
    for (let i = 0; i <= 96; i++) {
      const t = (i / 96) * Math.PI * 2;
      const bend = 1 + 0.16 * Math.sin(2 * t + seed + k * 0.22) + 0.09 * Math.sin(3 * t + seed * 1.7 - k * 0.15)
                     + 0.05 * Math.sin(5 * t + seed * 0.6);
      points.push(`${(x + Math.cos(t) * r * bend).toFixed(1)},${(y + Math.sin(t) * r * bend * 0.82).toFixed(1)}`);
    }
    paths.push(`M${points.join("L")}Z`);
  }
  return paths;
}

const LAYOUTS: Record<string, Hill[]> = {
  full: [
    { x: 1180, y: 180, rings: 16, step: 34, seed: 0.4 },
    { x: 180, y: 760, rings: 14, step: 36, seed: 2.1 },
    { x: 760, y: 980, rings: 9, step: 40, seed: 4.2 },
  ],
  // Wide, short headers: hills along the top edge.
  corner: [
    { x: 1250, y: 110, rings: 12, step: 30, seed: 1.2 },
    { x: 560, y: 330, rings: 8, step: 34, seed: 3.4 },
  ],
};

export default function Contours({ layout = "full", className = "" }: { layout?: keyof typeof LAYOUTS; className?: string }) {
  const hills = useMemo(() => LAYOUTS[layout].map(rings), [layout]);
  return (
    <svg className={"contours " + className} viewBox="0 0 1440 900"
         preserveAspectRatio={layout === "corner" ? "xMaxYMin slice" : "xMidYMid slice"} aria-hidden="true">
      {hills.map((paths, h) => (
        <g key={h} className={`contour-hill hill-${h}`}>
          {paths.map((d, i) => <path key={i} d={d} className={i % 4 === 3 ? "index" : ""} />)}
        </g>
      ))}
    </svg>
  );
}
