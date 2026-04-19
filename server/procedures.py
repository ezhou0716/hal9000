"""Emergency-response procedures that HAL can execute on crew request.

Each procedure is a state-mutation function. When the `execute_procedure`
tool is dispatched (see tools.py), the handler looks up the named
procedure here and applies it to ShipState — reversing the damage
of the corresponding anomaly so the crew experiences a real recovery
on telemetry (pCO2 drops, cabin pressure stops falling, etc.).

These aren't high-fidelity ISS crew procedures. They're demo-scale
compressions: one tool call ≈ one "do the whole emergency checklist".
Real ISS response for a hull breach is a multi-step hatch-close
sequence taking minutes; here we compress it into an instantaneous
state reset so the voice-confirmation → recovery cycle fits in a
demo window.

Corpus references (full procedures) live in server/corpus/.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from telemetry import ShipState


def _remove_anomaly(state: ShipState, name: str) -> None:
    if name in state.active_anomalies:
        state.active_anomalies.remove(name)


# Module names rendered for spoken lines. Keep these in sync with the
# interior-area enum. Capitalised for TTS naturalness.
_MODULE_DISPLAY = {
    "tranquility": "Tranquility",
    "destiny":     "Destiny",
    "kibo_jpm":    "Kibo",
    "kibo_jlp":    "Kibo Logistics",
    "cupola":      "the Cupola",
    "unity":       "Unity",
    "harmony":     "Harmony",
    "columbus":    "Columbus",
    "pmm":         "the PMM",
    "airlock":     "the Airlock",
}

_CREW_DISPLAY = {
    "armaan":   "Armaan",
    "ethan":    "Ethan",
    "samarjit": "Samarjit",
}


def _module_name(key: str) -> str:
    return _MODULE_DISPLAY.get(key, key)


def _crew_name(key: str) -> str:
    return _CREW_DISPLAY.get(key, key.capitalize())


def seal_breach(state: ShipState) -> str:
    """Close hatches + plug hull leak. Stops atmospheric venting."""
    state.params.leak_rate_kg_s = 0.0
    _remove_anomaly(state, "slow_o2_leak")
    # Even if cabin pressure dropped during the emergency, the
    # crew-in-sealed-module assumption means atmospheric loss halts
    # immediately. Bring p_total back toward nominal over a few
    # ticks implicitly — the integrator will stabilise once leak=0.
    return "Hatches closed. Cabin is sealed. Pressure loss arrested."


def recover_cdra(state: ShipState) -> str:
    """Clear the CDRA regen fault and scrub the accumulated CO2."""
    state.params.cdra_efficiency = 1.0
    state.params.cdra_bleed_kg_s = 0.0
    _remove_anomaly(state, "cdra_regen_fail")
    # Simulate a hard scrub pass — pCO2 returns to nominal immediately.
    # Real CDRA would take ~hours; demo compresses.
    if state.pp_co2_kpa > 0.45:
        state.pp_co2_kpa = 0.40
    return "CDRA secondary bed online. Carbon dioxide scrubbing restored."


def isolate_nh3_loop(state: ShipState) -> str:
    """Shut off the leaking external ammonia loop."""
    state.params.nh3_leak_kg_s = 0.0
    _remove_anomaly(state, "ammonia_loop_leak")
    _remove_anomaly(state, "toxic_atmosphere_nh3")
    # ATA pressure stabilises where it is; no quick-fill mechanism
    # in the sim. Loop temps return to nominal on next orbit pass.
    return "Ammonia loop A isolated. Leak halted. Loop B carrying full load."


def suppress_fire(state: ShipState) -> str:
    """Deploy fire suppression + vent affected module."""
    state.params.mtl_pump_health = 1.0
    _remove_anomaly(state, "iatcs_mtl_pump_fail")
    _remove_anomaly(state, "cabin_fire")
    # Cabin temp drops back to setpoint once cooling is restored.
    if state.cabin_t_c > 25.0:
        state.cabin_t_c = 22.5
    return "Fire suppression deployed. Affected segment depressurised and cleared."


def desaturate_cmgs(state: ShipState) -> str:
    """Execute a desat burn — zero accumulated CMG momentum."""
    state.cmg_momentum_frac = 0.10
    _remove_anomaly(state, "cmg_saturation")
    return "Desaturation burn complete. Control-moment-gyro momentum nominal."


PROCEDURES: dict[str, Callable[[ShipState], str]] = {
    "seal_breach":      seal_breach,
    "recover_cdra":     recover_cdra,
    "isolate_nh3_loop": isolate_nh3_loop,
    "suppress_fire":    suppress_fire,
    "desaturate_cmgs":  desaturate_cmgs,
}


def execute(state: ShipState, action: str) -> str:
    """Dispatch a named procedure. Returns the human-readable
    confirmation line HAL will speak. Raises KeyError on unknown
    action so tools.dispatch can report it as a failed_call."""
    fn = PROCEDURES[action]
    return fn(state)


# ---- Multi-step orchestrator: seal_breach ---------------------------
#
# Runs as an asyncio.Task scheduled by tools._execute_procedure_handler
# when the crew orders a hull-breach response. Each step:
#   1. synthesises Piper TTS for a spoken line (cache-hit at runtime —
#      `tts.prerender_canned_audio` warms the cache at startup)
#   2. broadcasts an AlertPayload over SSE (gate='procedure_step')
#      so the client plays the audio + updates the alert HUD
#   3. injects the line into conversation history so follow-ups have
#      context ("you said pressure was holding — at what reading?")
#   4. mutates ShipState if the step represents a real action (evacuate
#      crew, close hatches)
#   5. sleeps before the next step for natural cadence
#
# Some steps also carry `client_directives` (set_view / navigate_to /
# highlight_part) so the audience SEES the action: camera flies to
# the breach, then to the safe haven, then to the exterior with the
# affected modules glowing red, then back to the interior. Spaced
# ~3 s apart so the Next.js router has time to mount the new scene
# before the next push.
#
# Caller passes broadcast (the AlertBroadcaster.broadcast bound method)
# and inject_history (the same _on_alert callback the ORA loop uses).
# Both are kept abstract so tests can pass mocks without standing up a
# real broadcaster.

_CREW_ACK_TIMEOUT_S = 180.0         # bail and continue if crew never confirms
_POST_VIEW_SWITCH_S = 1.0           # let the new scene render before next line
_POST_STEP_GAP_S = 0.4              # natural breath between steps
_POST_ACK_S = 1.5                   # let "Acknowledged." finish before Phase B
_AUDIO_DONE_TIMEOUT_S = 60.0        # bail if client never POSTs audio_done
_WPS = 2.0                          # used only as the audio_done timeout's lower bound


def _audio_duration_s(text: str) -> float:
    """Estimate Piper TTS playback duration from word count, used as
    the lower bound of the audio_done timeout fallback so a runaway
    line doesn't time out at 60s."""
    return max(2.0, len(text.split()) / _WPS + 5.0)


# Cached short response HAL speaks when the crew Space-confirms during
# the orchestrator's pause. Text matches the "Acknowledged." entry
# pre-rendered by tts.prerender_canned_audio.
CREW_ACK_REPLY = "Acknowledged."


# Module-level registry of audio-done events keyed by alert event_id.
# The client POSTs /api/procedure/audio_done after each step's audio
# finishes playing; the server endpoint sets the matching event,
# unblocking the orchestrator's wait. Server-timed sleeps are
# unreliable because Piper audio length is hard to predict — this
# makes the orchestrator strictly sequential on real audio playback,
# not on a guess.
_audio_done_events: dict[str, "asyncio.Event"] = {}


def register_audio_done_waiter(event_id: str) -> "asyncio.Event":
    """Create and register an asyncio.Event keyed by event_id. Caller
    should await it after broadcasting the alert, with a timeout fallback,
    and pop the entry in finally."""
    ev = asyncio.Event()
    _audio_done_events[event_id] = ev
    return ev


def signal_audio_done(event_id: str) -> bool:
    """Called by the /api/procedure/audio_done endpoint when the client
    finishes playing a HAL audio clip. Returns True if a waiter was
    registered for that id (and was just unblocked), False otherwise."""
    ev = _audio_done_events.get(event_id)
    if ev is None:
        return False
    ev.set()
    return True


def discard_audio_done_waiter(event_id: str) -> None:
    _audio_done_events.pop(event_id, None)


# ---- Generalised orchestrator: ProcedureSpec table + queue ----------
#
# Every procedure (seal_breach, recover_cdra, isolate_nh3_loop,
# suppress_fire, desaturate_cmgs) renders the same 4-card demo flow:
#   1. diagnose (with optional exterior/interior view + highlight)
#   2. ask_crew (persistent — pauses for crew safety confirmation,
#                ONLY if spec.crew_risk is True)
#   3. execute (mutates ShipState via spec.mutation)
#   4. complete (SECURED theme via completion=True; mitigated highlight)
# Followed by a closure broadcast (gate="resolved") that clears the
# lingering EMERGENCY banner from HalAlertHud.
#
# A single asyncio.Lock serialises orchestrators so only one runs at a
# time; concurrent requests queue FIFO. The /ops "Active Incidents"
# panel polls `status_snapshot()` to render the running + queued list.


@dataclass(frozen=True)
class ProcedureSpec:
    """Configuration for one procedure's full demo-style orchestrator.

    `mutation` is a sync callable (state -> None|str). The string return
    is discarded by the orchestrator — we have our own scripted lines.
    Existing functions like `seal_breach` qualify directly.
    """

    procedure: str
    anomaly_keys: tuple[str, ...]
    severity: str                       # "emergency" | "warning" | "caution"
    module: str                         # canonical module for AlertPayload
    highlight_part: str | None          # exterior part to glow red/purple
    interior_area: str | None           # interior area for navigate_to (unused for now)
    crew_risk: bool                     # True → pause at ask_crew
    canned_alert_text: str              # spoken by the initial canned alert
    lines: dict[str, str]               # "diagnose" / "ask_crew" / "execute" / "complete"
    mutation: Callable[[ShipState], object] = field(default=lambda _s: None)


PROCEDURE_SPECS: dict[str, ProcedureSpec] = {
    "seal_breach": ProcedureSpec(
        procedure="seal_breach",
        anomaly_keys=("slow_o2_leak",),
        severity="emergency",
        module="main_modules",
        highlight_part="main_modules",
        interior_area=None,
        crew_risk=True,
        canned_alert_text=(
            "Priority alert. Hull breach detected in the Destiny "
            "laboratory. Commander, don emergency oxygen."
        ),
        lines={
            "diagnose": "Procedure two A: isolate Destiny via Node 1 forward and Node 2 aft hatch closure.",
            "ask_crew": "Commander, confirm the crew is clear of Destiny.",
            "execute":  "Closing Node 1 and Node 2 hatches. Destiny isolated.",
            "complete": "Containment complete. Cabin pressure holding.",
        },
        mutation=seal_breach,
    ),
    "recover_cdra": ProcedureSpec(
        procedure="recover_cdra",
        anomaly_keys=("cdra_regen_fail",),
        severity="caution",
        module="tranquility",
        highlight_part=None,
        interior_area="tranquility",
        crew_risk=False,
        canned_alert_text=(
            "Caution. Carbon dioxide scrubber regeneration fault. "
            "Partial pressure of CO2 is rising."
        ),
        lines={
            "diagnose": "Procedure CDRA one: switch to secondary adsorption bed and purge primary.",
            "ask_crew": "",  # unused — crew_risk=False
            "execute":  "Switching to CDRA bed two. Purging bed one.",
            "complete": "Carbon dioxide scrubbing restored. Partial pressure returning to nominal.",
        },
        mutation=recover_cdra,
    ),
    "isolate_nh3_loop": ProcedureSpec(
        procedure="isolate_nh3_loop",
        anomaly_keys=("ammonia_loop_leak", "toxic_atmosphere_nh3"),
        severity="warning",
        module="s0_truss",
        highlight_part="s0_truss",
        interior_area=None,
        crew_risk=True,
        canned_alert_text=(
            "Warning. External ammonia loop A leak detected on the "
            "starboard truss."
        ),
        lines={
            "diagnose": "Procedure TCS two: isolate Loop A and transfer thermal load to Loop B.",
            "ask_crew": "Commander, confirm no ammonia indication in cabin atmosphere.",
            "execute":  "Closing Loop A isolation valves. Loop B carrying full thermal load.",
            "complete": "External ammonia leak halted. Thermal control nominal on Loop B.",
        },
        mutation=isolate_nh3_loop,
    ),
    "suppress_fire": ProcedureSpec(
        procedure="suppress_fire",
        anomaly_keys=("iatcs_mtl_pump_fail", "cabin_fire"),
        severity="emergency",
        module="destiny",
        highlight_part=None,
        interior_area="destiny",
        crew_risk=True,
        canned_alert_text=(
            "Emergency. Thermal anomaly in Destiny. Fire suppression "
            "required."
        ),
        lines={
            "diagnose": "Procedure Fire one: power down the affected rack and deploy portable suppression.",
            "ask_crew": "Commander, confirm the crew is clear of Destiny and wearing breathing apparatus.",
            "execute":  "Powering down Destiny experiment racks. Suppression deployed.",
            "complete": "Fire suppressed. Cabin temperature stabilising.",
        },
        mutation=suppress_fire,
    ),
    "desaturate_cmgs": ProcedureSpec(
        procedure="desaturate_cmgs",
        anomaly_keys=("cmg_saturation",),
        severity="caution",
        module="main_modules",
        highlight_part=None,
        interior_area=None,
        crew_risk=False,
        canned_alert_text=(
            "Caution. Control-moment-gyro momentum approaching envelope "
            "saturation."
        ),
        lines={
            "diagnose": "Procedure CMG one: schedule a reboost thruster burn to unwind momentum.",
            "ask_crew": "",
            "execute":  "Desaturation burn executing. Momentum unwinding.",
            "complete": "CMG momentum reset to nominal. Attitude control restored.",
        },
        mutation=desaturate_cmgs,
    ),
}


# ---- Orchestrator queue (single-runner serial FIFO) -----------------

_orchestrator_lock = asyncio.Lock()
_orchestrator_running: str | None = None
_orchestrator_queue: list[str] = []   # procedure names, FIFO


def status_snapshot() -> dict:
    """For /api/debug/orchestrator_status. Polled by /ops + the
    audience ActiveIncidentsPanel to render the running + queued list
    as compact chips (NOT another card on top of the orchestrator's
    procedure_step alerts)."""
    return {
        "running": _orchestrator_running,
        "queued":  list(_orchestrator_queue),
    }


def reset_queue_state() -> None:
    """Test/setup helper — wipes the running flag + queue. Called by
    /api/debug/full_reset so a fresh demo run starts clean."""
    global _orchestrator_running
    _orchestrator_running = None
    _orchestrator_queue.clear()


def procedure_running_or_queued(procedure: str) -> bool:
    """Dedupe check for auto-launch. Returns True if the named
    procedure is currently executing OR waiting on the lock — used by
    `ora.process_event` to skip broadcasting + scheduling a duplicate
    orchestrator when a cooldown re-fire of the same anomaly arrives
    mid-procedure."""
    return _orchestrator_running == procedure or procedure in _orchestrator_queue


# Reverse maps so the observer can find the right procedure from an
# AlertEvent's name + source.
_ANOMALY_TO_PROCEDURE: dict[str, str] = {
    # Populated below after PROCEDURE_SPECS exists so edits to one
    # table stay in sync. Caller uses spec_for_event_name().
}
_THRESHOLD_TO_PROCEDURE: dict[str, str] = {
    "rapid_depress":    "seal_breach",
    "po2_critical":     "seal_breach",
    "pco2_caution":     "recover_cdra",
    "pco2_warning":     "recover_cdra",
    "cabin_overtemp":   "suppress_fire",
    "ata_pressure_low": "isolate_nh3_loop",
    "cmg_saturation":   "desaturate_cmgs",
    # Intentionally no entry for po2_low / battery_low /
    # sarj_current_high — those are observational thresholds without a
    # 1-shot recovery, the observer just narrates them.
}


def spec_for_event_name(name: str, source: str) -> ProcedureSpec | None:
    """Map an AlertEvent's (name, source) to the matching ProcedureSpec,
    or None if the event doesn't have a procedural response. Used by
    `ora.process_event` to decide whether to auto-launch the orchestrator
    when an observer or threshold event fires."""
    if source == "anomaly":
        proc_name = _ANOMALY_TO_PROCEDURE.get(name)
    elif source == "threshold":
        proc_name = _THRESHOLD_TO_PROCEDURE.get(name)
    else:
        return None
    return PROCEDURE_SPECS.get(proc_name) if proc_name else None


# Populate the anomaly → procedure reverse map from the spec table.
for _spec in PROCEDURE_SPECS.values():
    for _key in _spec.anomaly_keys:
        _ANOMALY_TO_PROCEDURE[_key] = _spec.procedure
del _spec, _key


# Static spoken lines used by the orchestrator. Listed here (rather
# than f-string-templated against `state`) so tts.prerender_canned_audio
# can warm the cache once at startup and the orchestrator's per-step
# TTS lookup is a dict hit instead of Piper synthesis.
#
# Phase A (auto, runs immediately when the operator clicks Rapid
# Depress): switches to exterior, lights up the affected modules in
# red, explains the breach, references the procedure, then asks the
# crew to confirm safety before proceeding.
#
# Pause: orchestrator awaits an asyncio.Event the run_turn handler
# fires when the crew presses Space (any spoken content — DEMO_MODE
# treats the audio as decorative).
#
# Phase B (resumes after crew confirms): closes hatches, mutates sim
# state, verifies, returns to interior.
#
# Lines kept tight — each step's pacing comes from `_audio_duration_s`
# which is word-count based, so verbose lines stretch the sequence
# noticeably. Aim for 8–18 words per line.
SEAL_BREACH_LINES = {
    # Phase A — brief action description, then ask
    "diagnose":  "Procedure two A: isolate Destiny via Node 1 forward and Node 2 aft hatch closure.",
    "ask_crew":  "Commander, confirm the crew is clear of Destiny.",
    # Phase B — one closure card, one completion card
    "close":     "Closing Node 1 and Node 2 hatches. Destiny isolated.",
    "complete":  "Containment complete. Cabin pressure holding.",
}


async def _emit_step(
    *,
    procedure: str,
    step_no: int,
    text: str,
    module: str,
    broadcast: Callable[["object"], Awaitable[None]],
    inject_history: Callable[["object"], None] | None,
    client_directives: list[dict] | None = None,
    extra_pause_s: float = 0.0,
    persistent: bool = False,
    completion: bool = False,
) -> None:
    """Synth + broadcast + inject one orchestrator step, then await
    the client's audio-done signal before returning. Optional
    `client_directives` ride along on the AlertPayload so the client
    can fire scene changes inline with playback. `extra_pause_s` adds
    a small breath after the audio finishes, used after view-switch
    directives so the new scene is visible before the next line."""
    # Local imports to avoid circular module graph (procedures →
    # ora/tts ← server). All three modules are loaded at startup, so
    # the import is a no-op after first call.
    from ora import AlertPayload
    from tts import synth_wav_base64

    audio_b64 = await asyncio.to_thread(synth_wav_base64, text)
    event_id = f"procedure:{procedure}:step_{step_no}:{int(time.time() * 1000)}"

    # Register the waiter BEFORE the broadcast so the client can never
    # POST audio_done before we're listening for it.
    done_event = register_audio_done_waiter(event_id)

    payload = AlertPayload(
        event_id=event_id,
        name=procedure,
        severity="advisory",
        module=module,
        text=text,
        audio_b64=audio_b64 or "",
        source="procedure",
        timestamp=time.time(),
        gate="procedure_step",
        client_directives=list(client_directives or []),
        persistent=persistent,
        completion=completion,
    )
    await broadcast(payload)
    if inject_history is not None:
        try:
            inject_history(payload)
        except Exception:  # noqa: BLE001
            pass
    # Block on the client's audio_done POST. Fallback timeout (max of
    # estimated audio duration + buffer, or _AUDIO_DONE_TIMEOUT_S) so
    # the orchestrator never hangs forever if the client never signals.
    timeout_s = max(_audio_duration_s(text), _AUDIO_DONE_TIMEOUT_S)
    try:
        await asyncio.wait_for(done_event.wait(), timeout=timeout_s)
    except asyncio.TimeoutError:
        print(
            f"[procedure] audio_done timeout after {timeout_s:.1f}s for {event_id}",
            flush=True,
        )
    finally:
        discard_audio_done_waiter(event_id)
    # Brief breath + optional scene-mount buffer for view-switch steps.
    await asyncio.sleep(_POST_STEP_GAP_S + extra_pause_s)


async def run_procedure_orchestrator(
    spec: ProcedureSpec,
    state: ShipState,
    broadcast: Callable[["object"], Awaitable[None]],
    inject_history: Callable[["object"], None] | None,
    crew_ack_event: "object | None" = None,
) -> None:
    """Generic 4-card orchestrator. Drives any ProcedureSpec through:

      Phase A (auto, ~10–20 s depending on lines):
        1. Diagnose — re-fires the spec.highlight_part directive (in
           emergency colour). Page should already be on /exterior from
           the canned alert; re-emitting keeps the visual anchored.
        2. Ask crew  — ONLY if spec.crew_risk. Persistent until next
           step replaces it. Orchestrator then awaits crew_ack_event.

      Phase B (after crew ack, or immediate if no crew_risk):
        3. Execute — speaks the action line, mutates state via
           spec.mutation.
        4. Complete — SECURED theme (completion=True) + mitigated
           highlight (purple). Closure broadcast follows to clear the
           top EMERGENCY banner.

    Procedures with `highlight_part=None` skip the visual directives
    on steps 1 + 4 (e.g. CMG desat — no exterior anchor).
    """
    step_no = 0

    # ---- Phase A — diagnose, then maybe ask crew ----------------

    step_no += 1
    diagnose_directives: list[dict] = []
    if spec.highlight_part:
        diagnose_directives.append({
            "name": "highlight_part",
            "arguments": {"part": spec.highlight_part, "risk": "emergency"},
        })
    await _emit_step(
        procedure=spec.procedure,
        step_no=step_no,
        text=spec.lines["diagnose"],
        module=spec.module,
        broadcast=broadcast,
        inject_history=inject_history,
        client_directives=diagnose_directives,
    )

    if spec.crew_risk:
        step_no += 1
        await _emit_step(
            procedure=spec.procedure,
            step_no=step_no,
            text=spec.lines["ask_crew"],
            module=spec.module,
            broadcast=broadcast,
            inject_history=inject_history,
            # Stays on screen until the next procedure_step replaces it
            # (i.e. until the crew confirms and Phase B begins).
            persistent=True,
        )

        # ---- Pause for crew confirmation -----------------------
        if crew_ack_event is not None:
            try:
                await asyncio.wait_for(
                    crew_ack_event.wait(),
                    timeout=_CREW_ACK_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                # Crew silent — proceed anyway so the demo doesn't hang.
                pass
            # Let HAL's "Acknowledged" reply finish playing on the client
            # before Phase B's first SSE step lands.
            await asyncio.sleep(_POST_ACK_S)

    # ---- Phase B — execute (mutate state) + complete ------------

    # Apply spec.mutation in the same beat as the spoken execute line.
    spec.mutation(state)
    step_no += 1
    await _emit_step(
        procedure=spec.procedure,
        step_no=step_no,
        text=spec.lines["execute"],
        module=spec.module,
        broadcast=broadcast,
        inject_history=inject_history,
    )

    # Final card: SECURED theme. If this procedure had a highlight,
    # fade it from emergency-red to mitigated-purple here.
    complete_directives: list[dict] = []
    if spec.highlight_part:
        complete_directives.append({
            "name": "highlight_part",
            "arguments": {"part": spec.highlight_part, "risk": "mitigated"},
        })
    step_no += 1
    await _emit_step(
        procedure=spec.procedure,
        step_no=step_no,
        text=spec.lines["complete"],
        module=spec.module,
        broadcast=broadcast,
        inject_history=inject_history,
        client_directives=complete_directives,
        completion=True,
    )

    # ---- Closure broadcast --------------------------------------
    # Clears the lingering canned-alert banner from HalAlertHud
    # (gate="resolved" is hidden by both HUDs, so its only job is to
    # update lastAlert away from the EMERGENCY/WARNING canned line).
    from ora import AlertPayload
    closure = AlertPayload(
        event_id=f"procedure:{spec.procedure}:resolved:{int(time.time() * 1000)}",
        name=spec.procedure,
        severity="advisory",
        module=spec.module,
        text=f"{spec.module.replace('_', ' ').title()} contained.",
        audio_b64="",
        source="procedure",
        timestamp=time.time(),
        gate="resolved",
        client_directives=[],
    )
    await broadcast(closure)
    if inject_history is not None:
        try:
            inject_history(closure)
        except Exception:  # noqa: BLE001
            pass


async def run_procedure_queued(
    spec: ProcedureSpec,
    state: ShipState,
    broadcast: Callable[["object"], Awaitable[None]],
    inject_history: Callable[["object"], None] | None,
    crew_ack_event: "object | None" = None,
) -> None:
    """Acquire the orchestrator lock + run. Concurrent requests queue
    FIFO. Updates the module-level `_orchestrator_running` /
    `_orchestrator_queue` so `status_snapshot()` reflects state for the
    /ops Active Incidents panel.
    """
    global _orchestrator_running
    _orchestrator_queue.append(spec.procedure)
    try:
        async with _orchestrator_lock:
            # Pop ourselves from the queue (we're at the head — FIFO,
            # but use remove() in case we got reordered by hand).
            try:
                _orchestrator_queue.remove(spec.procedure)
            except ValueError:
                pass
            _orchestrator_running = spec.procedure
            try:
                await run_procedure_orchestrator(
                    spec, state, broadcast, inject_history, crew_ack_event,
                )
            finally:
                _orchestrator_running = None
    except Exception:
        # Defensive — make sure a crashed orchestrator doesn't leave us
        # stuck with a phantom entry in the queue.
        try:
            _orchestrator_queue.remove(spec.procedure)
        except ValueError:
            pass
        raise


# Backwards-compat shim — the seal_breach button + tools handler still
# import this name. New callers should use run_procedure_queued with
# the seal_breach spec.
async def seal_breach_orchestrator(
    state: ShipState,
    broadcast: Callable[["object"], Awaitable[None]],
    inject_history: Callable[["object"], None] | None,
    crew_ack_event: "object | None" = None,
) -> None:
    await run_procedure_orchestrator(
        PROCEDURE_SPECS["seal_breach"],
        state, broadcast, inject_history, crew_ack_event,
    )


def all_procedure_lines() -> list[str]:
    """All static spoken lines + canned alert texts across every
    ProcedureSpec — fed to `tts.prerender_canned_audio` at server
    startup so each procedure's narration is cache-instant."""
    out: list[str] = []
    for spec in PROCEDURE_SPECS.values():
        out.append(spec.canned_alert_text)
        for line in spec.lines.values():
            if line.strip():
                out.append(line)
    return out


def all_seal_breach_lines() -> list[str]:
    """Backwards-compat alias for tests + any caller still expecting
    only the seal_breach narration."""
    return [
        line for line in PROCEDURE_SPECS["seal_breach"].lines.values()
        if line.strip()
    ]
