"use client";

import { useCallback, useEffect, useRef } from "react";

import {
  base64ToArrayBuffer,
  blobToInt16Pcm,
  defaultServerUrl,
} from "@/lib/halAudio";
import {
  CANVAS_PX,
  type Phase,
  attachVisualizer,
} from "@/lib/halVisualizer";
import { useRouter } from "next/navigation";
import { executeClientDirectives, type ClientDirective } from "@/lib/halTools";
import {
  HAL_ALERT_AUDIO_DONE_EVENT,
  HAL_ALERT_EVENT,
} from "@/hooks/useHalAlerts";

const SERVER = process.env.NEXT_PUBLIC_HAL_SERVER ?? defaultServerUrl();
const READY_IDLE_MS = 6000;

/**
 * Module-level dedup of alert event_ids that have already been
 * queued for playback. Page navigations (e.g. set_view directives
 * from the orchestrator) cause brief overlap where two HalAlertHud
 * instances both receive the same SSE frame and both dispatch
 * HAL_ALERT_EVENT — without dedup we'd queue + play each alert
 * twice. Module-level Set survives React unmount/remount, so it
 * persists through navigation. Cap is large enough for a multi-hour
 * session of alerts but bounded so we don't grow forever.
 */
const PLAYED_EVENT_IDS = new Set<string>();
const PLAYED_EVENT_IDS_MAX = 1024;
function markEventPlayed(id: string): boolean {
  // Returns true if this is the FIRST time we've seen `id` (caller
  // should play). Returns false if already seen (caller should skip).
  if (!id) return true; // missing id — best-effort, don't dedup
  if (PLAYED_EVENT_IDS.has(id)) return false;
  PLAYED_EVENT_IDS.add(id);
  if (PLAYED_EVENT_IDS.size > PLAYED_EVENT_IDS_MAX) {
    // Drop the oldest entry to keep the set bounded.
    const first = PLAYED_EVENT_IDS.values().next().value;
    if (first !== undefined) PLAYED_EVENT_IDS.delete(first);
  }
  return true;
}

export default function HalVoice() {
  const router = useRouter();
  const phaseRef = useRef<Phase>("idle");
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const analyserRef = useRef<AnalyserNode | null>(null);

  const recorderRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const micAnalyserRef = useRef<AnalyserNode | null>(null);
  const playingSourceRef = useRef<AudioBufferSourceNode | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const cancelledRef = useRef(false);
  const speakingTimeoutRef = useRef<number | null>(null);
  const idleTimeoutRef = useRef<number | null>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    return attachVisualizer({ canvas, phaseRef, analyserRef });
  }, []);

  // Pre-create the AudioContext at mount (allowed without a user
  // gesture; just stays suspended). Without this the first Space
  // press has to: (a) instantiate the AudioContext, (b) await
  // ctx.resume(), (c) await getUserMedia, (d) await server thinking,
  // (e) decode the recorded webm — all serially. Pre-init shaves the
  // (a) cost off the critical path.
  useEffect(() => {
    if (!audioCtxRef.current && typeof window !== "undefined") {
      try {
        audioCtxRef.current = new AudioContext();
      } catch {
        /* SSR or a browser without WebAudio — fall through to the
           lazy path the rest of the file already handles. */
      }
    }
    // Resume the context on the very first user gesture (any key,
    // any pointer down). Browsers auto-suspend until then. Doing it
    // here, rather than waiting until the user presses Space and
    // record-start awaits resume, removes ~50-150 ms from the first
    // turn's perceived latency.
    let resumed = false;
    const earlyResume = () => {
      if (resumed) return;
      const ac = audioCtxRef.current;
      if (!ac || ac.state !== "suspended") {
        resumed = true;
        return;
      }
      ac.resume().catch(() => {});
      resumed = true;
    };
    window.addEventListener("keydown", earlyResume, { once: true });
    window.addEventListener("pointerdown", earlyResume, { once: true });
    return () => {
      window.removeEventListener("keydown", earlyResume);
      window.removeEventListener("pointerdown", earlyResume);
    };
  }, []);

  const stopMicStream = useCallback(() => {
    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
    micAnalyserRef.current = null;
    analyserRef.current = null;
  }, []);

  const getAudioCtx = useCallback(async () => {
    let ac = audioCtxRef.current;
    if (!ac) {
      ac = new AudioContext();
      audioCtxRef.current = ac;
    }
    if (ac.state === "suspended") await ac.resume();
    return ac;
  }, []);

  const clearSpeakingTimeout = useCallback(() => {
    if (speakingTimeoutRef.current !== null) {
      window.clearTimeout(speakingTimeoutRef.current);
      speakingTimeoutRef.current = null;
    }
  }, []);

  const clearIdleTimer = useCallback(() => {
    if (idleTimeoutRef.current !== null) {
      window.clearTimeout(idleTimeoutRef.current);
      idleTimeoutRef.current = null;
    }
  }, []);

  const scheduleIdleFade = useCallback(() => {
    clearIdleTimer();
    idleTimeoutRef.current = window.setTimeout(() => {
      idleTimeoutRef.current = null;
      if (phaseRef.current === "ready") {
        phaseRef.current = "idle";
      }
    }, READY_IDLE_MS);
  }, [clearIdleTimer]);

  const enterReady = useCallback(() => {
    phaseRef.current = "ready";
    scheduleIdleFade();
  }, [scheduleIdleFade]);

  /** Grab the mic once (needs a user gesture) and keep it live. The
   *  visualizer reads from its analyser during recording; the stream
   *  is reused across turns so the user only grants permission once. */
  const ensureMicStream = useCallback(async () => {
    if (streamRef.current && micAnalyserRef.current) return;
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    });
    streamRef.current = stream;
    const ac = await getAudioCtx();
    const src = ac.createMediaStreamSource(stream);
    const ana = ac.createAnalyser();
    ana.fftSize = 2048;
    ana.smoothingTimeConstant = 0.5;
    src.connect(ana);
    micAnalyserRef.current = ana;
    analyserRef.current = ana;
  }, [getAudioCtx]);

  const startRecording = useCallback(async () => {
    clearIdleTimer();
    // Flip the phase first so HAL's eye appears instantly. Mic setup
    // (getUserMedia, AudioContext init, etc.) takes ~1 s the first time
    // and would otherwise block the visualizer transition until it
    // resolved. Revert to idle if setup fails.
    phaseRef.current = "recording";
    try {
      await ensureMicStream();
      const stream = streamRef.current;
      if (!stream) throw new Error("no mic stream");
      analyserRef.current = micAnalyserRef.current;

      const rec = new MediaRecorder(stream);
      chunksRef.current = [];
      rec.ondataavailable = (e) => e.data.size && chunksRef.current.push(e.data);
      rec.onstop = async () => {
        const blob = new Blob(chunksRef.current, { type: rec.mimeType || "audio/webm" });
        await processRecording(blob);
      };
      recorderRef.current = rec;
      rec.start();
    } catch {
      stopMicStream();
      phaseRef.current = "idle";
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [clearIdleTimer]);

  const stopRecording = useCallback(() => {
    recorderRef.current?.stop();
    recorderRef.current = null;
  }, []);

  /**
   * Play `audioB64` through the singleton AudioContext and return a
   * Promise that resolves when the audio truly finishes (driven by
   * `src.onended`, with a per-playback fallback timer that is cleared
   * before any next playback begins). Previous bug: the fallback
   * setTimeout was stored on a shared ref and could fire for a
   * completed playback while a new one was active, calling
   * `playingSourceRef.current.stop()` and chopping the new audio
   * mid-sentence. Each playback now owns its own `finished` flag
   * and timer handle, scoped to the closure.
   */
  const playReplyAudio = useCallback(
    (audioB64: string): Promise<void> => {
      return new Promise<void>((resolve) => {
        (async () => {
          const ac = await getAudioCtx();
          const audioBuf = await ac.decodeAudioData(
            base64ToArrayBuffer(audioB64),
          );
          if (cancelledRef.current) {
            resolve();
            return;
          }

          const src = ac.createBufferSource();
          const ana = ac.createAnalyser();
          ana.fftSize = 1024;
          ana.smoothingTimeConstant = 0.35;
          src.buffer = audioBuf;
          src.connect(ana);
          ana.connect(ac.destination);

          analyserRef.current = ana;
          playingSourceRef.current = src;
          phaseRef.current = "speaking";

          let finished = false;
          let fallbackTimer: number | null = null;

          const finish = () => {
            if (finished) return;
            finished = true;
            if (fallbackTimer !== null) {
              window.clearTimeout(fallbackTimer);
              fallbackTimer = null;
            }
            // ONLY tear down state if the source we're finishing is
            // still the active one. Without this guard, an old
            // playback's onended/timeout could stop a newer playback
            // that's now active (the cause of "premature ending").
            if (playingSourceRef.current === src) {
              try { src.stop(); } catch {}
              playingSourceRef.current = null;
              analyserRef.current = micAnalyserRef.current;
              enterReady();
            }
            resolve();
          };

          src.onended = finish;
          // Fallback in case onended doesn't fire (Safari edge cases).
          // 2x buffer duration + 1 s — safely past any real ending.
          const fallbackMs = Math.max(1500, audioBuf.duration * 2000 + 1000);
          fallbackTimer = window.setTimeout(finish, fallbackMs);

          src.start();
        })().catch((err) => {
          console.warn("[HalVoice] playReplyAudio failed", err);
          resolve();
        });
      });
    },
    [enterReady, getAudioCtx],
  );

  const processRecording = useCallback(
    async (blob: Blob) => {
      if (cancelledRef.current) {
        cancelledRef.current = false;
        phaseRef.current = "idle";
        return;
      }
      phaseRef.current = "thinking";

      const ctrl = new AbortController();
      abortRef.current = ctrl;
      try {
        const pcm = await blobToInt16Pcm(blob);
        const res = await fetch(`${SERVER}/api/voice`, {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream" },
          body: pcm,
          signal: ctrl.signal,
        });
        if (!res.ok) throw new Error(`server ${res.status}`);
        const json = (await res.json()) as {
          audio?: string;
          client_directives?: ClientDirective[];
        };
        if (cancelledRef.current) { cancelledRef.current = false; return; }

        executeClientDirectives(json.client_directives ?? [], { router });

        if (!json.audio) {
          enterReady();
          return;
        }
        await playReplyAudio(json.audio);
      } catch (err) {
        if ((err as Error).name !== "AbortError") enterReady();
      } finally {
        abortRef.current = null;
      }
    },
    [enterReady, playReplyAudio, router],
  );

  const cancel = useCallback(() => {
    cancelledRef.current = true;
    abortRef.current?.abort();
    clearSpeakingTimeout();
    clearIdleTimer();
    try { recorderRef.current?.stop(); } catch {}
    recorderRef.current = null;
    try { playingSourceRef.current?.stop(); } catch {}
    playingSourceRef.current = null;
    stopMicStream();
    phaseRef.current = "idle";
  }, [clearIdleTimer, clearSpeakingTimeout, stopMicStream]);

  useEffect(() => {
    const isEditable = (el: EventTarget | null) => {
      const node = el as HTMLElement | null;
      return (
        !!node &&
        (node.tagName === "INPUT" ||
          node.tagName === "TEXTAREA" ||
          node.isContentEditable)
      );
    };
    const onKey = (e: KeyboardEvent) => {
      if (isEditable(e.target)) return;
      if (e.key === "Escape") {
        if (phaseRef.current !== "idle") {
          e.preventDefault();
          cancel();
        }
        return;
      }
      if (e.key !== " " && e.code !== "Space") return;
      if (e.repeat) return;
      e.preventDefault();
      const cur = phaseRef.current;
      if (cur === "recording") {
        stopRecording();
      } else if (cur === "idle" || cur === "ready") {
        startRecording();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [cancel, startRecording, stopRecording]);

  /**
   * Sequential queue for proactive alert audio. The seal_breach
   * orchestrator emits N steps over SSE; each must play in full
   * before the next plays AND the server must learn when each one
   * ended (POST /api/procedure/audio_done) so it can schedule the
   * next step. Procedure-step alerts always queue. Non-procedure
   * alerts (canned, llm) play if HAL is idle and are dropped if HAL
   * is mid-conversation — same as the prior behaviour, but they too
   * POST audio_done at the end so any server-side waiter (e.g. the
   * inject_and_orchestrate endpoint waiting on the canned alert)
   * unblocks.
   */
  const alertQueueRef = useRef<
    Array<{ audio_b64: string; event_id: string; gate: string }>
  >([]);
  const queueProcessingRef = useRef(false);

  const postAudioDone = useCallback((event_id: string) => {
    fetch(`${SERVER}/api/procedure/audio_done`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ event_id }),
    }).catch(() => {
      /* server down or stopped — orchestrator's fallback timeout will save it */
    });
  }, []);

  const processAlertQueue = useCallback(async () => {
    if (queueProcessingRef.current) return;
    queueProcessingRef.current = true;
    try {
      while (alertQueueRef.current.length > 0) {
        const item = alertQueueRef.current.shift();
        if (!item) break;
        cancelledRef.current = false;
        try {
          await playReplyAudio(item.audio_b64);
        } catch (err) {
          console.warn("[HalVoice] queued alert playback failed", err);
        }
        // Tell the server (orchestrator pacing) AND any HUD listening
        // for the in-page completion (HalAlertHud's fade-out timer).
        postAudioDone(item.event_id);
        try {
          window.dispatchEvent(
            new CustomEvent(HAL_ALERT_AUDIO_DONE_EVENT, {
              detail: { event_id: item.event_id },
            }),
          );
        } catch {
          /* event dispatch shouldn't ever throw, but keep the
             queue draining if it somehow does */
        }
      }
    } finally {
      queueProcessingRef.current = false;
    }
  }, [playReplyAudio, postAudioDone]);

  useEffect(() => {
    const handler = (ev: Event) => {
      const detail = (ev as CustomEvent<{
        audio_b64?: string;
        event_id?: string;
        gate?: string;
      }>).detail;
      const audioB64 = detail?.audio_b64;
      const eventId = detail?.event_id ?? "";
      const gate = detail?.gate ?? "";
      if (!audioB64) return;

      // Module-level dedup. During page navigation (e.g. set_view
      // directives) two HalAlertHud instances briefly overlap and
      // both dispatch HAL_ALERT_EVENT for the same SSE frame —
      // without this guard, the audio plays twice.
      if (!markEventPlayed(eventId)) return;

      // Procedure steps must always queue and play in order — the
      // server's orchestrator awaits our audio_done POST before
      // emitting the next step.
      if (gate === "procedure_step") {
        alertQueueRef.current.push({ audio_b64: audioB64, event_id: eventId, gate });
        void processAlertQueue();
        return;
      }

      // Non-procedure alerts: drop if HAL is mid-turn (don't barge
      // in on a Q&A reply). Otherwise queue + play; the queue still
      // POSTs audio_done so any server-side waiter (canned alert
      // before orchestrator) unblocks.
      const p = phaseRef.current;
      if (p === "recording" || p === "thinking" || p === "speaking") return;
      alertQueueRef.current.push({ audio_b64: audioB64, event_id: eventId, gate });
      void processAlertQueue();
    };
    window.addEventListener(HAL_ALERT_EVENT, handler);
    return () => window.removeEventListener(HAL_ALERT_EVENT, handler);
  }, [processAlertQueue]);

  useEffect(() => {
    return () => {
      recorderRef.current?.stop();
      playingSourceRef.current?.stop();
      streamRef.current?.getTracks().forEach((t) => t.stop());
      audioCtxRef.current?.close().catch(() => {});
    };
  }, []);

  return (
    <div
      aria-hidden
      className="pointer-events-none fixed left-1/2 bottom-0 z-10 -translate-x-1/2"
      style={{ width: CANVAS_PX, height: CANVAS_PX }}
    >
      <canvas ref={canvasRef} className="w-full h-full" />
    </div>
  );
}
