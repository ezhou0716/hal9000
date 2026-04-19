"""Reasoner + Actor tiers of the ORA (Observer-Reasoner-Actor) loop.

Reasoner: for advisory/caution events (and warnings without canned_text),
calls the cloud LLM with a structured ALERT/SILENT gate. Emergency
events with canned_text bypass the gate — hull breach is not the
moment to round-trip to Gemini.

Actor: synthesises TTS, broadcasts the payload to all connected SSE
subscribers, and invokes a caller-supplied `on_alert` callback (the
server uses this to inject a synthetic assistant turn into conversation
history so follow-ups like "what procedure?" work naturally).

The cloud-proxy / Piper TTS calls are both blocking (httpx.Client +
onnxruntime); we wrap them in asyncio.to_thread so the 1-Hz ORA loop
doesn't stall while the gate is thinking.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, asdict, field
from typing import Any, Callable

import cactus_proxy
from observer import AlertEvent, Observer
from telemetry import ShipState
from tts import synth_wav_base64


# Gate prompt. Kept deliberately short — this runs many times per
# demo and every token is TTFT. The structured ALERT/SILENT contract
# lets us parse with a regex rather than trusting free-form prose.
_GATE_SYSTEM = (
    "You are a gating function deciding whether HAL 9000 (the onboard "
    "AI) should interrupt the crew to announce an anomaly. You reply "
    "with exactly one of these two shapes, nothing else:\n"
    "\n"
    "  ALERT: <one to two sentences HAL will speak to the crew>\n"
    "  SILENT: <brief reason to skip>\n"
    "\n"
    "Decision rules:\n"
    "  1. ALERT only if the situation needs crew attention within "
    "the next few minutes.\n"
    "  2. If the condition could be safely ignored for 30+ minutes "
    "with no cascade risk, choose SILENT.\n"
    "  3. ALERT lines are in HAL's voice: calm, precise, address "
    "the crew by name where appropriate (Commander Armaan, Flight "
    "Engineer Ethan, Flight Engineer Samarjit). Lead with one "
    "specific fact and one recommended action.\n"
    "  4. Do not speculate beyond the anomaly summary and the "
    "provided ship state.\n"
    "  5. Never include markdown or code fences. Never emit tool "
    "calls.\n"
)


# Structured-output parser. Non-greedy inner match; anchor at line
# start so a misformatted 'SILENT' inside an ALERT line doesn't win.
_ALERT_RE = re.compile(r"(?:^|\n)\s*ALERT\s*:\s*(.+?)(?:\n\s*$|\Z)",
                       re.IGNORECASE | re.DOTALL)
_SILENT_RE = re.compile(r"(?:^|\n)\s*SILENT\s*:", re.IGNORECASE)


@dataclass
class AlertPayload:
    """Shape delivered to SSE subscribers and written to conversation
    history. `audio_b64` is a full base64 WAV, playable directly in
    the browser via AudioContext.decodeAudioData.

    `client_directives` lets a server-side step (e.g. an orchestrator
    sub-step) drive scene changes inline with the spoken line — the
    `useHalAlerts` hook dispatches them via `executeClientDirectives`
    after audio playback fires. Optional; default empty list.
    """

    event_id: str
    name: str
    severity: str
    module: str | None
    text: str             # what HAL will say
    audio_b64: str
    source: str           # "anomaly" | "threshold"
    timestamp: float
    gate: str             # "canned" | "llm"
    client_directives: list[dict] = field(default_factory=list)
    # If > 0, the client delays dispatching `client_directives` by
    # this many ms after the SSE arrives — used so visual changes
    # land in sync with a specific sentence in the audio (e.g. the
    # rapid_depress alert fires the highlight when HAL says "I am
    # bringing up the exterior view…", not at the start of the
    # priority-alert announcement).
    directive_delay_ms: int = 0
    # When True, the client overlay holding this alert (e.g.
    # ProcedureProgressHud) skips its auto-dismiss timer and waits for
    # a subsequent alert to replace it. Used by the orchestrator's
    # crew-confirmation step so the "Commander, confirm crew clear of
    # Destiny" card stays on screen until the crew actually responds.
    persistent: bool = False
    # When True, the client overlay renders this alert in the
    # post-emergency / "secured" theme: muted purple border + a SECURED
    # pill replacing the step counter. Used by the orchestrator's
    # final containment-complete step so the closure card visually
    # matches the mitigated highlight on the exterior modules.
    completion: bool = False


class AlertBroadcaster:
    """Fan-out channel for SSE subscribers. Each subscriber is an
    asyncio.Queue; broadcast pushes a copy to every queue.

    Queues are bounded (maxsize=16) — if a subscriber falls behind, we
    drop the oldest payload to make room rather than block the
    broadcaster (slow-consumer quarantine)."""

    def __init__(self, per_sub_capacity: int = 16):
        self._subscribers: list[asyncio.Queue[AlertPayload]] = []
        self._lock = asyncio.Lock()
        self._cap = per_sub_capacity

    async def subscribe(self) -> asyncio.Queue[AlertPayload]:
        q: asyncio.Queue[AlertPayload] = asyncio.Queue(maxsize=self._cap)
        async with self._lock:
            self._subscribers.append(q)
        return q

    async def unsubscribe(self, q: asyncio.Queue[AlertPayload]) -> None:
        async with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    async def broadcast(self, payload: AlertPayload) -> None:
        async with self._lock:
            targets = list(self._subscribers)
        for q in targets:
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                # Drop oldest then retry; if it still fails, skip.
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    pass

    def subscriber_count(self) -> int:
        return len(self._subscribers)


def _build_gate_messages(event: AlertEvent) -> list[dict[str, Any]]:
    snap_lines = []
    for k, v in event.snapshot.items():
        if isinstance(v, float):
            snap_lines.append(f"  {k} = {v:.3f}")
        else:
            snap_lines.append(f"  {k} = {v}")
    user = (
        f"Anomaly: {event.name} (severity: {event.severity}, "
        f"source: {event.source})\n"
        f"Summary: {event.summary}\n"
        f"Relevant state at detection:\n"
        + "\n".join(snap_lines)
        + "\n\nReply with ALERT or SILENT per the system instructions."
    )
    return [
        {"role": "system", "content": _GATE_SYSTEM},
        {"role": "user", "content": user},
    ]


def _parse_gate(text: str) -> tuple[str, str]:
    """Return ('alert', line) or ('silent', reason).

    Malformed replies default to silent — we'd rather miss a soft
    alert than spuriously interrupt the crew on a hallucinated ALERT."""
    stripped = (text or "").strip()
    if not stripped:
        return "silent", "empty gate response"
    m = _ALERT_RE.search(stripped)
    if m:
        line = m.group(1).strip()
        # Strip any trailing SILENT:… accidentally glued on.
        line = re.split(r"\n\s*SILENT\s*:", line, maxsplit=1,
                        flags=re.IGNORECASE)[0].strip()
        if line:
            return "alert", line
    if _SILENT_RE.search(stripped):
        return "silent", stripped
    return "silent", f"malformed gate response: {stripped[:120]!r}"


async def _run_gate(event: AlertEvent, *, timeout_s: float = 8.0) -> tuple[str, str]:
    """Call the cloud proxy for an ALERT/SILENT verdict.

    Returns one of:
      ('alert', line)           — gate approved, speak `line`
      ('silent', reason)        — gate reasoned SILENT, respect it
      ('unreachable', reason)   — proxy failed (timeout/network/HTTP)

    The caller distinguishes 'silent' (intentional) from 'unreachable'
    (no verdict) — when the proxy is down, we don't want a network
    blip to mute a non-advisory anomaly. See process_event."""
    # cactus_proxy.complete is synchronous (httpx.Client). Offload so
    # we don't block the asyncio event loop.
    resp = await asyncio.to_thread(
        cactus_proxy.complete,
        _build_gate_messages(event),
        tools=None,
        pcm_data=None,
        local_draft="",
        timeout_s=timeout_s,
    )
    if not resp.get("ok"):
        return "unreachable", f"gate_unreachable: {resp.get('error')}"
    return _parse_gate(resp.get("response", ""))


_auto_launch_scheduler: Callable[[AlertEvent, str], None] | None = None


def set_auto_launch_scheduler(cb: Callable[[AlertEvent, str], None] | None) -> None:
    """Called by server.py at lifespan startup. The callback takes
    `(event, procedure_name)` and schedules the orchestrator with the
    server-side lifecycle wrapping (alerts pause, sim reset, etc.).
    process_event invokes it after broadcasting an alert whose
    (name, source) maps to a ProcedureSpec."""
    global _auto_launch_scheduler
    _auto_launch_scheduler = cb


async def process_event(
    event: AlertEvent,
    broadcaster: AlertBroadcaster,
    on_alert: Callable[[AlertPayload], None] | None = None,
    *,
    use_llm_gate: bool = True,
    client_directives: list[dict] | None = None,
    directive_delay_ms: int = 0,
) -> AlertPayload | None:
    """Run Reasoner + Actor for one event.

    If `event.canned_text` is set, skip the LLM gate and speak the
    canned line (emergency/warning fast-path). Otherwise optionally
    run the gate; if the gate says SILENT, drop the event and return
    None. `use_llm_gate=False` is for tests + `/api/debug/fire_alert`
    where the operator wants an unconditional broadcast.

    Auto-launch: if the event's (name, source) maps to a ProcedureSpec
    and no matching orchestrator is already running/queued, schedule
    it after broadcasting via the `_auto_launch_scheduler` callback.
    This is how observer-detected anomalies preemptively trigger HAL's
    response procedures — the audience sees the alert and the
    procedure start simultaneously, no operator click required.
    """
    import procedures  # local to avoid import cycle

    # Dedupe check — skip entirely (no broadcast, no auto-launch) when
    # a matching procedure is already in flight. Stops cooldown re-fires
    # of the same anomaly from stomping the procedure's cards with a
    # duplicate canned alert at t+60s.
    if event.source in ("anomaly", "threshold"):
        auto_spec = procedures.spec_for_event_name(event.name, event.source)
        if auto_spec and procedures.procedure_running_or_queued(auto_spec.procedure):
            print(
                f"[ora] suppressing {event.event_id}: "
                f"procedure {auto_spec.procedure} already in flight",
                flush=True,
            )
            return None

    # For anomaly-sourced events with a matching procedure, promote the
    # spec's canned_alert_text onto the event so the broadcast matches
    # the /ops-button flow exactly (same words, same audio cache hit).
    if event.source == "anomaly":
        promoted = procedures.spec_for_event_name(event.name, event.source)
        if promoted and not event.canned_text:
            from dataclasses import replace as _replace
            event = _replace(event, canned_text=promoted.canned_alert_text)

    gate_kind = "canned"
    line: str

    if event.canned_text:
        line = event.canned_text
    elif not use_llm_gate:
        # Unconditional path: speak the summary directly.
        line = event.summary
        gate_kind = "operator"
    else:
        verdict, payload_text = await _run_gate(event)
        if verdict == "alert":
            line = payload_text
            gate_kind = "llm"
        elif verdict == "unreachable" and event.severity != "advisory":
            # Proxy is down but the anomaly is non-trivial. Don't let
            # network weather mute a warning/caution/emergency — fall
            # back to the observer's own summary text. Advisory-level
            # sub-alarm drift still goes silent (safe default).
            line = event.summary
            gate_kind = "fallback_summary"
            print(
                f"[ora] event {event.event_id} gate unreachable, "
                f"falling back to summary ({payload_text[:80]})",
                flush=True,
            )
        else:
            print(
                f"[ora] event {event.event_id} → SILENT ({payload_text[:100]})",
                flush=True,
            )
            return None

    audio_b64 = await asyncio.to_thread(synth_wav_base64, line)
    payload = AlertPayload(
        event_id=event.event_id,
        name=event.name,
        severity=event.severity,
        module=event.module,
        text=line,
        audio_b64=audio_b64,
        source=event.source,
        timestamp=event.timestamp,
        gate=gate_kind,
        client_directives=list(client_directives or []),
        directive_delay_ms=directive_delay_ms,
    )
    await broadcaster.broadcast(payload)
    if on_alert is not None:
        try:
            on_alert(payload)
        except Exception as e:  # noqa: BLE001
            print(f"[ora] on_alert callback error: {e}", flush=True)
    print(
        f"[ora] alert fired: {event.event_id} gate={gate_kind} "
        f"sev={event.severity} text={line[:80]!r}",
        flush=True,
    )

    # Auto-launch the matching orchestrator. Operator-sourced events
    # skip this — the /ops endpoint does its own scheduling with the
    # full lifecycle wrap. Observer/threshold events get picked up
    # here so HAL preemptively runs the procedure without needing a
    # button click or voice command.
    if event.source in ("anomaly", "threshold") and _auto_launch_scheduler:
        launch_spec = procedures.spec_for_event_name(event.name, event.source)
        if launch_spec and not procedures.procedure_running_or_queued(
            launch_spec.procedure
        ):
            try:
                _auto_launch_scheduler(event, launch_spec.procedure)
                print(
                    f"[ora] auto-launched procedure {launch_spec.procedure} "
                    f"from event {event.event_id}",
                    flush=True,
                )
            except Exception as e:  # noqa: BLE001
                print(f"[ora] auto-launch scheduler error: {e}", flush=True)

    return payload


async def ora_loop(
    state_getter: Callable[[], ShipState | None],
    observer: Observer,
    broadcaster: AlertBroadcaster,
    on_alert: Callable[[AlertPayload], None] | None,
    stop_event: asyncio.Event,
    *,
    poll_hz: float = 1.0,
    enabled_getter: Callable[[], bool] | None = None,
) -> None:
    """Background coroutine. Polls the sim state, scans, processes.

    `enabled_getter` lets the operator pause proactive alerts mid-demo
    via a flag (see /api/debug/alerts/enable, /api/debug/alerts/pause).
    When disabled the observer still scans (so cooldown state stays
    accurate) but events are dropped before the Reasoner.
    """
    interval = 1.0 / poll_hz
    while not stop_event.is_set():
        state = state_getter()
        if state is not None:
            try:
                events = observer.scan(state)
            except Exception as e:  # noqa: BLE001
                print(f"[ora] observer.scan error: {e}", flush=True)
                events = []
            if events and (enabled_getter is None or enabled_getter()):
                for ev in events:
                    try:
                        await process_event(ev, broadcaster, on_alert)
                    except Exception as e:  # noqa: BLE001
                        print(f"[ora] process_event error for {ev.event_id}: {e}",
                              flush=True)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue


def payload_to_sse(payload: AlertPayload) -> bytes:
    """Encode a payload as a single SSE `data:` frame. Clients receive
    a single-line JSON object per message; fields are stable across the
    Phase-2 protocol."""
    body = json.dumps(asdict(payload), separators=(",", ":"))
    return f"data: {body}\n\n".encode("utf-8")
