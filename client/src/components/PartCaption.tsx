"use client";

import { useSearchParams } from "next/navigation";
import { isCanonicalPart, SHIP_PARTS } from "@/lib/shipParts";

/**
 * Top-center DOM overlay for the currently-highlighted exterior part.
 * Guaranteed visible regardless of what goes on inside the Canvas
 * (bloom, Html portal quirks, etc.). Companion to the in-scene anchored
 * info card rendered inside <ISSExteriorScene>. The in-scene card owns
 * the close-X affordance; this banner is purely a title strip.
 *
 * When `?risk=<severity>` is present (proactive-alert auto-focus),
 * prepends an ISS C&W severity pill so the text banner communicates
 * threat alongside the scene's Fresnel colour swap.
 */

const CLASS_LABEL: Record<string, string> = {
  emergency: "CLASS 1 · EMERGENCY",
  warning:   "CLASS 2 · WARNING",
  caution:   "CLASS 3 · CAUTION",
  advisory:  "CLASS 4 · ADVISORY",
  mitigated: "MITIGATED · DAMAGED",
};

// Warm-red accent echoes halVisualizer palette — Class 1/2 pop off
// the monochrome banner. Class 3/4 stay white-dim so routine alerts
// don't visually scream.
const URGENT = new Set(["warning", "emergency"]);
// Post-emergency muted purple — matches the mitigated Fresnel
// palette in ISSExteriorScene so the scene tint and the caption pill
// agree. Same low-saturation tone as the rest of the HUD.
const MITIGATED_PURPLE = "rgb(180, 155, 230)";

export default function PartCaption() {
  const searchParams = useSearchParams();
  const raw = searchParams.get("highlight");
  if (!isCanonicalPart(raw)) return null;
  const entry = SHIP_PARTS[raw];
  const risk = searchParams.get("risk");
  const classLabel = risk ? CLASS_LABEL[risk] ?? null : null;
  const urgent = risk ? URGENT.has(risk) : false;
  const mitigated = risk === "mitigated";
  // Status row label:
  //   mitigated  → DAMAGED · CONTAINED  (post-emergency closure)
  //   any class  → AFFECTED              (active alert)
  //   plain      → HIGHLIGHTING          (informational)
  const statusLabel = mitigated
    ? "Damaged · Contained"
    : classLabel
      ? "Affected"
      : "Highlighting";

  return (
    <div className="pointer-events-none fixed top-hud-inset left-1/2 -translate-x-1/2 z-30 select-none">
      <div className="flex flex-col items-center leading-tight">
        {classLabel && (
          <span
            className="font-mono uppercase tracking-[0.3em] text-[9px] mb-1"
            style={{
              color: mitigated
                ? MITIGATED_PURPLE
                : urgent
                  ? "rgb(255, 120, 80)"
                  : undefined,
            }}
          >
            ● {classLabel}
          </span>
        )}
        <span className="font-mono uppercase tracking-[0.3em] text-[9px] text-white-dim">
          {statusLabel}
        </span>
        <span className="font-serif text-[28px] text-white mt-1 leading-none">
          {entry.displayName}
        </span>
      </div>
    </div>
  );
}
