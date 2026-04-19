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
    step_no: int,
    text: str,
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
    event_id = f"procedure:seal_breach:step_{step_no}:{int(time.time() * 1000)}"

    # Register the waiter BEFORE the broadcast so the client can never
    # POST audio_done before we're listening for it.
    done_event = register_audio_done_waiter(event_id)

    payload = AlertPayload(
        event_id=event_id,
        name="seal_breach",
        severity="advisory",
        module="main_modules",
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


async def seal_breach_orchestrator(
    state: ShipState,
    broadcast: Callable[["object"], Awaitable[None]],
    inject_history: Callable[["object"], None] | None,
    crew_ack_event: "object | None" = None,
) -> None:
    """Run the hull-breach containment procedure as an interactive
    multi-phase sequence:

      Phase A (auto, ~25 s):
        1. Switch to exterior + light up main modules in red
        2. Reference the on-board emergency procedure
        3. Ask the crew to confirm safety in Destiny

      Pause: await crew confirmation. The /api/voice handler sets
      `crew_ack_event` when the crew Space-presses with the
      orchestrator paused. Bails after _CREW_ACK_TIMEOUT_S to avoid
      hanging the demo if the crew is silent.

      Phase B (resumes after crew confirms, ~12 s):
        4. Close Node 1 forward hatch
        5. Close Node 2 aft hatch (mutates state — leak halted)
        6. Verify bulkhead pressure
        7. Containment complete — return to interior view

    HAL does not have crew-location tooling — Phase A asks the
    operator out loud rather than reading state.
    """
    step_no = 0

    # ---- Phase A — combined diagnose+procedure, then ask -------

    step_no += 1
    await _emit_step(
        step_no=step_no,
        text=SEAL_BREACH_LINES["diagnose"],
        broadcast=broadcast,
        inject_history=inject_history,
        # The page is already on /exterior with the highlight (the
        # canned alert fired those directives). Re-emitting the
        # highlight here keeps it active in case the user switched
        # tabs in between, but no view change is needed.
        client_directives=[
            {"name": "highlight_part",
             "arguments": {"part": "main_modules", "risk": "emergency"}},
        ],
    )

    step_no += 1
    await _emit_step(
        step_no=step_no,
        text=SEAL_BREACH_LINES["ask_crew"],
        broadcast=broadcast,
        inject_history=inject_history,
        # Stays on screen until the next procedure_step replaces it
        # (i.e. until the crew confirms and Phase B begins).
        persistent=True,
    )

    # ---- Pause for crew confirmation ---------------------------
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
        # before Phase B's first SSE step lands and the audio queue
        # collides.
        await asyncio.sleep(_POST_ACK_S)

    # ---- Phase B — close hatches + confirm ----------------------

    # Hatch closure mutates state with the spoken line.
    state.params.leak_rate_kg_s = 0.0
    _remove_anomaly(state, "slow_o2_leak")
    step_no += 1
    await _emit_step(
        step_no=step_no,
        text=SEAL_BREACH_LINES["close"],
        broadcast=broadcast,
        inject_history=inject_history,
    )

    step_no += 1
    await _emit_step(
        step_no=step_no,
        text=SEAL_BREACH_LINES["complete"],
        broadcast=broadcast,
        inject_history=inject_history,
        # Final visual state: fade the affected modules from red to
        # mitigated purple. The caption picks up the new risk and
        # switches to "DAMAGED · CONTAINED" via PartCaption.
        client_directives=[
            {"name": "highlight_part",
             "arguments": {"part": "main_modules", "risk": "mitigated"}},
        ],
        # Render this step with the SECURED theme on the client
        # (purple border + SECURED pill).
        completion=True,
    )

    # Post-procedure closure broadcast: clears the lingering EMERGENCY
    # banner from HalAlertHud. No audio (HAL just spoke the
    # containment line), no client_directives (the green highlight
    # already fired with the final step). HalAlertHud + ProcedureProgressHud
    # both filter out gate="resolved" so this payload's only job is to
    # update lastAlert away from the canned emergency.
    from ora import AlertPayload
    closure = AlertPayload(
        event_id=f"procedure:seal_breach:resolved:{int(time.time() * 1000)}",
        name="seal_breach",
        severity="advisory",
        module="main_modules",
        text="Destiny isolated. Emergency contained.",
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


def all_seal_breach_lines() -> list[str]:
    """All static spoken lines emitted by `seal_breach_orchestrator`,
    for tts.prerender_canned_audio to warm at startup."""
    return list(SEAL_BREACH_LINES.values())
