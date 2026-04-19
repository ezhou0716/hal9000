"use client";

import { useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";

import { defaultServerUrl } from "@/lib/halAudio";
import { executeClientDirectives } from "@/lib/halTools";


/**
 * Global event bus so a proactive alert can route its audio through
 * HalVoice's AudioContext + analyser — the one the visualizer is
 * already wired to. Without this, alert audio played on a separate
 * context and HAL's eye stayed idle while it "spoke".
 *
 * HalVoice listens on `window.addEventListener(HAL_ALERT_EVENT, ...)`.
 */
export const HAL_ALERT_EVENT = "hal-alert-audio";

/**
 * Fired by HalVoice after a queued alert audio finishes playing.
 * `event_id` matches the originating SSE alert. HalAlertHud listens
 * for this so its banner fade is tied to actual audio completion
 * instead of a wall-clock guess.
 */
export const HAL_ALERT_AUDIO_DONE_EVENT = "hal-alert-audio-done";

/** sessionStorage keys. Two things persist across navigations:
 *
 *   1. `LAST_ALERT_KEY` — the single most-recent alert, used to drive
 *      the banner, EmergencyFlash, and anything bound to lastAlert
 *      when the page remounts mid-navigation.
 *
 *   2. `MODULE_SEVERITY_KEY` — a map of module → severity built up
 *      as alerts arrive. The halTools risk-enrichment reads this
 *      when HAL emits a navigate_to / highlight_part so the
 *      destination scene can tint based on whichever alert actually
 *      matches the target module. Previously riskParam only looked
 *      at the latest alert — if a later cooldown re-fire had
 *      overwritten the interesting emergency with an unrelated
 *      caution, the scene rendered blue because the module IDs
 *      didn't match.
 *
 * Per-tab (sessionStorage, not localStorage) so operator/audience
 * windows don't stomp each other.
 */
const LAST_ALERT_KEY = "hal9000.lastAlert";
const MODULE_SEVERITY_KEY = "hal9000.moduleSeverity";

export function readPersistedAlert(): HalAlert | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.sessionStorage.getItem(LAST_ALERT_KEY);
    if (!raw) return null;
    return JSON.parse(raw) as HalAlert;
  } catch {
    return null;
  }
}

function writePersistedAlert(alert: HalAlert | null): void {
  if (typeof window === "undefined") return;
  try {
    if (alert === null) {
      window.sessionStorage.removeItem(LAST_ALERT_KEY);
    } else {
      window.sessionStorage.setItem(LAST_ALERT_KEY, JSON.stringify(alert));
    }
  } catch {
    /* quota / disabled — not fatal */
  }
}

/** Read the module-severity index. Returns a plain dict; callers
 *  look up by module name to get the severity of the most-recent
 *  alert that targeted that module. */
export function readModuleSeverityIndex(): Record<string, string> {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.sessionStorage.getItem(MODULE_SEVERITY_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return typeof parsed === "object" && parsed !== null ? parsed : {};
  } catch {
    return {};
  }
}

function updateModuleSeverityIndex(alert: HalAlert): void {
  if (typeof window === "undefined") return;
  if (!alert.module) return;
  try {
    const idx = readModuleSeverityIndex();
    idx[alert.module] = alert.severity;
    window.sessionStorage.setItem(MODULE_SEVERITY_KEY, JSON.stringify(idx));
  } catch {
    /* no-op */
  }
}

export type HalAlertAudioEvent = CustomEvent<{
  audio_b64: string;
  text: string;
  event_id: string;
  gate: string;
}>;

/**
 * SSE subscriber for HAL's proactive alert stream (Phase 2 ORA loop).
 *
 * When the server-side Observer flags an anomaly and the Reasoner
 * gate approves, the Actor broadcasts a payload via
 * `GET /api/alerts/stream`. This hook subscribes, plays the
 * TTS audio, optionally focuses the 3D scene on the offending
 * module, and exposes `lastAlert` for HUD rendering.
 *
 * Mount once per page. The native EventSource auto-reconnects on
 * transient errors with its built-in backoff, so we do not retry
 * manually.
 */

export type HalAlertSeverity =
  | "advisory"
  | "caution"
  | "warning"
  | "emergency";

export type HalAlert = {
  event_id: string;
  name: string;
  severity: HalAlertSeverity;
  module: string | null;
  text: string;
  audio_b64: string;
  source: string; // "anomaly" | "threshold" | "operator" | "procedure"
  timestamp: number;
  gate: string; // "canned" | "llm" | "operator" | "procedure_step" | "resolved"
  /**
   * Optional client-side tool calls the alert wants to fire alongside
   * its narration. Used by the seal_breach orchestrator to drive scene
   * choreography (set_view / navigate_to / highlight_part) inline with
   * each spoken step. Dispatched via executeClientDirectives after the
   * audio dispatch fires.
   */
  client_directives?: { name: string; arguments: Record<string, unknown> }[];
  /**
   * Optional ms to wait before firing client_directives. Used so a
   * visual change (e.g. exterior + highlight) lands in sync with a
   * specific sentence in the audio rather than at audio start.
   */
  directive_delay_ms?: number;
  /**
   * When true, overlays that show this alert (notably
   * ProcedureProgressHud) skip their auto-dismiss timer and wait for
   * a subsequent alert to replace it. Used for the crew-confirmation
   * step which must stay on screen until the crew responds.
   */
  persistent?: boolean;
  /**
   * When true, renders the alert in the post-emergency "SECURED"
   * theme: muted purple border + SECURED pill. Used by the
   * containment-complete step at the end of the seal_breach
   * orchestrator to match the mitigated highlight on the exterior
   * modules.
   */
  completion?: boolean;
};

export type UseHalAlertsOptions = {
  enabled?: boolean;
  /** Invoked once per alert received (after audio playback starts). */
  onAlert?: (alert: HalAlert) => void;
  /**
   * If true (default), an alert's `module` field drives a
   * navigate_to / highlight_part directive so the scene follows the
   * anomaly. Disable when the demo team wants HAL to speak without
   * steering the camera.
   */
  autoFocus?: boolean;
  /**
   * If true, don't play the alert's base64 WAV locally. Used by the
   * operator /ops panel so HAL's voice isn't duplicated across the
   * audience browser and the operator's backstage browser.
   */
  mute?: boolean;
  /**
   * If false, suppress dispatch of `alert.client_directives`. Use this
   * for secondary subscribers (e.g. ProcedureProgressHud) so a single
   * SSE frame doesn't trigger duplicate router pushes from each
   * mounted hook instance. Default true.
   */
  dispatchDirectives?: boolean;
  /** Bounded alert history size; default 50. */
  historyLimit?: number;
};

// Kept in sync with client/src/lib/interiorAreas.ts; duplicated here
// as a plain list to avoid an import cycle with next/navigation.
const INTERIOR_MODULES = new Set([
  "pmm",
  "unity",
  "harmony",
  "tranquility",
  "cupola",
  "destiny",
  "columbus",
  "kibo_jpm",
  "kibo_jlp",
  "airlock",
]);

export function useHalAlerts(opts: UseHalAlertsOptions = {}) {
  const {
    enabled = true,
    // Default off per the 2026-04-19 test session. Auto-navigating
    // pages when an alert fires caused a mount race — the fire-page's
    // HalAlertHud + EmergencyFlash unmounted before they could render
    // the alert, and the destination page's fresh useHalAlerts had
    // no lastAlert state. The UX is also better: HAL announces in
    // place, then asks the crew if they'd like to see the affected
    // region, and emits navigate_to / highlight_part in response to
    // a voice "yes". Callers who want the old behaviour can still
    // opt in explicitly.
    autoFocus = false,
    mute = false,
    dispatchDirectives = true,
    historyLimit = 50,
  } = opts;
  const onAlertRef = useRef(opts.onAlert);
  // Stash the callback in a ref so changing it doesn't tear down the
  // EventSource every render.
  useEffect(() => {
    onAlertRef.current = opts.onAlert;
  }, [opts.onAlert]);

  // Seed from sessionStorage so the banner, EmergencyFlash, and
  // anything else bound to lastAlert survives a page navigation.
  const [lastAlert, setLastAlert] = useState<HalAlert | null>(() =>
    readPersistedAlert(),
  );
  const [alertHistory, setAlertHistory] = useState<HalAlert[]>([]);
  const router = useRouter();

  useEffect(() => {
    if (!enabled) return;
    if (typeof window === "undefined") return; // SSR guard

    const url = `${defaultServerUrl()}/api/alerts/stream`;
    const es = new EventSource(url);

    es.onmessage = async (ev) => {
      let alert: HalAlert;
      try {
        alert = JSON.parse(ev.data) as HalAlert;
      } catch (err) {
        console.warn("[useHalAlerts] malformed SSE payload", err);
        return;
      }

      setLastAlert(alert);
      writePersistedAlert(alert);
      updateModuleSeverityIndex(alert);
      setAlertHistory((prev) => {
        const next = [alert, ...prev];
        return next.length > historyLimit ? next.slice(0, historyLimit) : next;
      });

      // Delegate playback to HalVoice via a CustomEvent. HalVoice owns
      // the singleton AudioContext + analyser that drives halVisualizer
      // — routing alert audio through it means HAL's eye animates while
      // speaking a proactive alert, identical to a Q&A reply. Also
      // prevents two AudioContexts from contending.
      if (!mute && alert.audio_b64) {
        try {
          window.dispatchEvent(
            new CustomEvent(HAL_ALERT_EVENT, {
              detail: {
                audio_b64: alert.audio_b64,
                text: alert.text,
                event_id: alert.event_id,
                gate: alert.gate,
              },
            }),
          );
        } catch (err) {
          console.warn("[useHalAlerts] alert audio dispatch failed", err);
        }
      }

      // Server-driven directives: orchestrator steps (and any future
      // alert source) can ride directives on the payload to drive
      // scene changes inline with the spoken line. Suppressed when
      // `dispatchDirectives=false` — used by secondary subscribers
      // (e.g. ProcedureProgressHud) to avoid duplicate router pushes.
      // `directive_delay_ms` lets the server pin the dispatch to a
      // specific moment in the audio (e.g. fire the red-highlight
      // exactly when HAL says "I am bringing up the exterior view").
      if (
        dispatchDirectives &&
        alert.client_directives &&
        alert.client_directives.length
      ) {
        const directives = alert.client_directives;
        const delay = Math.max(0, alert.directive_delay_ms ?? 0);
        const fire = () => {
          try {
            executeClientDirectives(directives, { router });
          } catch (err) {
            console.warn("[useHalAlerts] alert directives failed", err);
          }
        };
        if (delay > 0) {
          window.setTimeout(fire, delay);
        } else {
          fire();
        }
      }

      // Scene auto-focus — route the alert's module to the existing
      // client directive dispatcher. The severity travels along as
      // `risk` so the scene can colour the highlight accordingly
      // (blue default → warm-red for warning/emergency).
      if (autoFocus && alert.module) {
        const isInterior = INTERIOR_MODULES.has(alert.module);
        const directive = isInterior
          ? {
              name: "navigate_to",
              arguments: { area: alert.module, risk: alert.severity },
            }
          : {
              name: "highlight_part",
              arguments: { part: alert.module, risk: alert.severity },
            };
        try {
          executeClientDirectives([directive], { router });
        } catch (err) {
          console.warn("[useHalAlerts] scene focus failed", err);
        }
      }

      onAlertRef.current?.(alert);
    };

    es.onerror = (err) => {
      // EventSource retries automatically with its own backoff. We
      // log once per transition so the console doesn't spam on a
      // flaky network.
      console.warn("[useHalAlerts] EventSource error", err);
    };

    return () => {
      es.close();
    };
    // Intentionally no `onAlert` in deps — callback is via ref.
  }, [enabled, autoFocus, mute, dispatchDirectives, historyLimit, router]);

  return { lastAlert, alertHistory };
}
