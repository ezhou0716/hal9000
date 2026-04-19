"use client";

import { useEffect, useState } from "react";

import { useHalAlerts, type HalAlert } from "@/hooks/useHalAlerts";


/**
 * Top-center procedure narration HUD for the seal_breach
 * orchestrator. Sits in the same screen position the regular
 * HalAlertHud occupies; HalAlertHud suppresses itself for
 * gate=procedure_step alerts so the two never stack. Each
 * procedure step replaces the previous banner — same banner,
 * fresh content — mirroring how HalAlertHud handles its single
 * "most recent alert" model.
 *
 * Themes:
 *   - default: amber/orange "CONTAINMENT PROCEDURE"
 *   - completion (final step, payload.completion=true): muted
 *     purple "SECURED" — matches the mitigated highlight palette.
 *
 * Persistent alerts (payload.persistent=true) skip the auto-dismiss
 * and stay until the next procedure_step replaces them — used for the
 * crew-confirmation prompt.
 */

const SUSTAIN_MS = 5000;
const FADE_MS = 800;
const POST_AUDIO_HOLD_MS = 400;
// Maximum age (seconds) of a procedure_step alert to display. Stops a
// stale procedure_step persisted in sessionStorage from being
// re-displayed when the user switches /↔/exterior tabs minutes after
// the procedure already completed and dismissed.
const MAX_AGE_S = 15;

function parseStepNo(eventId: string): number | null {
  const m = eventId.match(/step_(\d+)/);
  return m ? parseInt(m[1], 10) : null;
}


export default function ProcedureProgressHud() {
  const { lastAlert } = useHalAlerts({
    mute: true,
    autoFocus: false,
    dispatchDirectives: false,
  });

  const [activeAlert, setActiveAlert] = useState<HalAlert | null>(null);
  const [stepNo, setStepNo] = useState<number | null>(null);
  const [dismissing, setDismissing] = useState(false);

  useEffect(() => {
    if (!lastAlert) return;
    if (lastAlert.gate !== "procedure_step") return;
    // Ignore stale alerts re-hydrated from sessionStorage on a fresh
    // page mount — they'd otherwise pop the final step's banner back
    // up every time the audience switches /↔/exterior tabs.
    const ageS = Date.now() / 1000 - lastAlert.timestamp;
    if (ageS > MAX_AGE_S) return;
    const step = parseStepNo(lastAlert.event_id);
    if (step === null) return;
    setActiveAlert(lastAlert);
    setStepNo(step);
    setDismissing(false);
  }, [lastAlert?.event_id, lastAlert]);

  useEffect(() => {
    if (!activeAlert) return;
    // Persistent alerts (e.g. "confirm crew clear of Destiny") sit
    // on screen until the next procedure_step arrives — i.e. until
    // the crew actually responds and Phase B starts.
    if (activeAlert.persistent) return;
    const dismissAt = window.setTimeout(
      () => setDismissing(true),
      SUSTAIN_MS,
    );
    const hideAt = window.setTimeout(() => {
      setActiveAlert(null);
      setStepNo(null);
      setDismissing(false);
    }, SUSTAIN_MS + FADE_MS);
    return () => {
      window.clearTimeout(dismissAt);
      window.clearTimeout(hideAt);
    };
  }, [activeAlert]);

  if (!activeAlert || stepNo === null) return null;

  const completion = !!activeAlert.completion;
  const accent = completion ? "rgb(180, 155, 230)" : "rgb(255, 170, 100)";
  const borderColor = completion
    ? "rgba(180, 155, 230, 0.55)"
    : "rgba(255, 130, 40, 0.55)";
  const glow = completion
    ? "0 0 24px rgba(180, 155, 230, 0.4), inset 0 0 12px rgba(180, 155, 230, 0.15)"
    : "0 0 24px rgba(255, 100, 30, 0.45), inset 0 0 12px rgba(255, 100, 30, 0.15)";
  const textShadow = completion
    ? "0 0 10px rgba(180, 155, 230, 0.35)"
    : "0 0 10px rgba(255, 130, 40, 0.3)";
  const headerLabel = completion
    ? "Containment Secured"
    : "Containment Procedure";
  const rightBadge = completion ? "SECURED" : `Step ${stepNo}`;

  return (
    <div
      className="fixed top-[5.25rem] left-1/2 -translate-x-1/2 z-30 pointer-events-none select-none"
      style={{
        opacity: dismissing ? 0 : 1,
        transition: `opacity ${FADE_MS}ms ease-out`,
      }}
      aria-live="assertive"
      aria-atomic="true"
    >
      <div
        className="bg-black/85 backdrop-blur-[2px] px-5 py-3 w-[min(640px,calc(100vw-2rem))] border"
        style={{ borderColor, boxShadow: glow }}
      >
        <div className="flex items-center gap-3 mb-2">
          <span
            className="font-mono uppercase tracking-[0.28em] text-[9px]"
            style={{ color: accent }}
          >
            {headerLabel}
          </span>
          <span
            className="ml-auto font-mono uppercase tracking-[0.18em] text-[9px]"
            style={{
              color: completion ? accent : undefined,
              fontSize: completion ? "11px" : undefined,
              letterSpacing: completion ? "0.32em" : undefined,
            }}
          >
            {rightBadge}
          </span>
        </div>
        <div
          className={
            completion
              ? "font-serif text-[17px] leading-snug text-white"
              : "font-serif text-[15px] leading-snug text-white"
          }
          style={{ textShadow }}
        >
          {activeAlert.text}
        </div>
      </div>
    </div>
  );
}
