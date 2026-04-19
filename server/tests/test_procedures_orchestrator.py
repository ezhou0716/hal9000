"""Tests for the seal_breach interactive orchestrator.

Captures broadcast payloads via a list-append fake so we can assert on
the sequence + payload metadata, then verifies state mutations matched
the step contract. Piper TTS + the inter-step sleeps are stubbed so
tests run instantly.

The orchestrator runs in two phases with a pause in the middle for
crew confirmation. Tests pre-set the asyncio.Event so the pause is
instantaneous.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import procedures
from telemetry import ShipState


@pytest.fixture(autouse=True)
def _stub_piper(monkeypatch):
    """Replace synth_wav_base64 so step emission doesn't load Piper."""
    import tts
    monkeypatch.setattr(tts, "synth_wav_base64", lambda text: "STUB_B64")
    return None


@pytest.fixture(autouse=True)
def _stub_sleep(monkeypatch):
    """Skip the orchestrator's pacing sleeps so tests run instantly."""
    async def _noop(_seconds):
        return None
    monkeypatch.setattr(procedures.asyncio, "sleep", _noop)
    return None


@pytest.fixture(autouse=True)
def _stub_to_thread(monkeypatch):
    """Run TTS in-thread so the threadpool doesn't hold up
    deterministic step counting in the pause test."""
    async def _direct(fn, *args, **kwargs):
        return fn(*args, **kwargs)
    monkeypatch.setattr(procedures.asyncio, "to_thread", _direct)
    return None


def _capture_broadcaster():
    """Build a fake broadcaster that captures payloads + immediately
    signals audio_done for each one. Mirrors what a real client would
    do after audio playback ends, so the orchestrator's per-step
    awaits resolve instantly in tests."""
    captured: list[Any] = []

    async def broadcast(payload: Any) -> None:
        captured.append(payload)
        procedures.signal_audio_done(payload.event_id)

    return captured, broadcast


def _run(coro):
    return asyncio.run(coro)


def _preset_ack_event() -> asyncio.Event:
    """Build an asyncio.Event already in the set state — the pause
    inside the orchestrator returns immediately."""
    ev = asyncio.Event()
    ev.set()
    return ev


def test_orchestrator_emits_four_steps_plus_closure():
    state = ShipState.nominal()
    state.params.leak_rate_kg_s = 0.05
    state.active_anomalies.append("slow_o2_leak")

    captured, broadcast = _capture_broadcaster()
    _run(procedures.seal_breach_orchestrator(
        state, broadcast, None, crew_ack_event=_preset_ack_event(),
    ))

    # Phase A (2 steps): diagnose, ask_crew
    # Phase B (2 steps): close, complete
    # + 1 closure broadcast (gate=resolved) clears the EMERGENCY
    # banner on HalAlertHud after the procedure ends.
    steps = [p for p in captured if p.gate == "procedure_step"]
    closures = [p for p in captured if p.gate == "resolved"]
    assert len(steps) == 4
    assert len(closures) == 1
    assert "procedure two" in steps[0].text.lower()
    assert "confirm the crew is clear" in steps[1].text.lower()
    assert "Closing Node 1 and Node 2" in steps[2].text
    assert "Containment complete" in steps[3].text
    # Closure carries no audio (no double-voice) and an advisory
    # severity (downgrades the C&W class).
    closure = closures[0]
    assert closure.audio_b64 == ""
    assert closure.severity == "advisory"


def test_orchestrator_seals_leak_and_clears_anomaly():
    state = ShipState.nominal()
    state.params.leak_rate_kg_s = 0.05
    state.active_anomalies.append("slow_o2_leak")

    captured, broadcast = _capture_broadcaster()
    _run(procedures.seal_breach_orchestrator(
        state, broadcast, None, crew_ack_event=_preset_ack_event(),
    ))

    assert state.params.leak_rate_kg_s == 0.0
    assert "slow_o2_leak" not in state.active_anomalies


def test_orchestrator_payload_metadata():
    state = ShipState.nominal()

    captured, broadcast = _capture_broadcaster()
    _run(procedures.seal_breach_orchestrator(
        state, broadcast, None, crew_ack_event=_preset_ack_event(),
    ))

    assert captured  # at least one step emitted
    seen_event_ids = set()
    for payload in captured:
        assert payload.severity == "advisory"
        assert payload.module == "main_modules"
        assert payload.source == "procedure"
        assert payload.gate in ("procedure_step", "resolved")
        if payload.gate == "procedure_step":
            assert payload.audio_b64 == "STUB_B64"
            assert payload.event_id.startswith("procedure:seal_breach:step_")
        else:  # resolved closure
            assert payload.audio_b64 == ""
            assert payload.event_id.startswith("procedure:seal_breach:resolved:")
        seen_event_ids.add(payload.event_id)
    # Each broadcast gets a unique event_id so SSE consumers can dedupe.
    assert len(seen_event_ids) == len(captured)


def test_orchestrator_invokes_history_callback_when_provided():
    state = ShipState.nominal()
    captured, broadcast = _capture_broadcaster()
    history: list[Any] = []
    _run(procedures.seal_breach_orchestrator(
        state, broadcast, lambda payload: history.append(payload),
        crew_ack_event=_preset_ack_event(),
    ))
    # Same number of history injections as broadcasts.
    assert len(history) == len(captured)


def test_orchestrator_emits_highlight_directives_on_first_and_final_steps():
    """Step 1 (diagnose) re-fires the main_modules emergency highlight;
    Step 4 (complete) fades the highlight to mitigated/green. Other
    steps + the closure broadcast carry no directives."""
    state = ShipState.nominal()
    captured, broadcast = _capture_broadcaster()
    _run(procedures.seal_breach_orchestrator(
        state, broadcast, None, crew_ack_event=_preset_ack_event(),
    ))

    steps = [p for p in captured if p.gate == "procedure_step"]
    assert steps[0].client_directives == [
        {"name": "highlight_part",
         "arguments": {"part": "main_modules", "risk": "emergency"}},
    ]
    assert steps[1].client_directives == []
    assert steps[2].client_directives == []
    assert steps[3].client_directives == [
        {"name": "highlight_part",
         "arguments": {"part": "main_modules", "risk": "mitigated"}},
    ]


def test_orchestrator_proceeds_on_crew_ack_timeout(monkeypatch):
    """If the crew never acknowledges, the orchestrator should still
    finish (via _CREW_ACK_TIMEOUT_S → asyncio.TimeoutError → continue)."""
    monkeypatch.setattr(procedures, "_CREW_ACK_TIMEOUT_S", 0.01)

    state = ShipState.nominal()
    captured, broadcast = _capture_broadcaster()
    ack = asyncio.Event()  # never set
    _run(procedures.seal_breach_orchestrator(
        state, broadcast, None, crew_ack_event=ack,
    ))
    # Full sequence still emitted (4 narrated steps + 1 closure).
    assert len(captured) == 5


def test_all_seal_breach_lines_returns_static_text():
    """Helper used by tts.prerender_canned_audio — every line must be
    a non-empty string that can be Piper-synthesised."""
    lines = procedures.all_seal_breach_lines()
    assert len(lines) == 4
    for line in lines:
        assert isinstance(line, str)
        assert line.strip()
        # No template placeholders left in static lines.
        assert "{" not in line and "}" not in line


def test_crew_ack_reply_constant_is_cacheable():
    assert procedures.CREW_ACK_REPLY
    assert isinstance(procedures.CREW_ACK_REPLY, str)
    assert procedures.CREW_ACK_REPLY.strip()


# ---- Generic ProcedureSpec orchestrator coverage --------------------


@pytest.mark.parametrize(
    "procedure_name", sorted(procedures.PROCEDURE_SPECS.keys())
)
def test_every_spec_runs_full_4_card_flow(procedure_name):
    """Every entry in PROCEDURE_SPECS produces:
       - diagnose step (with highlight directive if spec.highlight_part)
       - ask_crew step ONLY if spec.crew_risk
       - execute step (mutates state via spec.mutation)
       - complete step (SECURED theme, mitigated highlight if applicable)
       - + 1 closure broadcast (gate=resolved) at the end
    """
    spec = procedures.PROCEDURE_SPECS[procedure_name]
    state = ShipState.nominal()
    # Inject the spec's first anomaly so the mutation has work to do.
    if spec.anomaly_keys:
        state.active_anomalies.append(spec.anomaly_keys[0])

    captured, broadcast = _capture_broadcaster()
    _run(procedures.run_procedure_orchestrator(
        spec, state, broadcast, None, crew_ack_event=_preset_ack_event(),
    ))

    steps = [p for p in captured if p.gate == "procedure_step"]
    closures = [p for p in captured if p.gate == "resolved"]

    expected_step_count = 4 if spec.crew_risk else 3
    assert len(steps) == expected_step_count, (
        f"{procedure_name} expected {expected_step_count} steps, got {len(steps)}"
    )
    assert len(closures) == 1

    # Every step is keyed to this procedure's name.
    for s in steps:
        assert s.name == procedure_name
        assert s.event_id.startswith(f"procedure:{procedure_name}:step_")

    # Final step carries the SECURED completion flag.
    assert steps[-1].completion is True

    # ask_crew step is persistent so it stays until crew confirms.
    if spec.crew_risk:
        assert steps[1].persistent is True

    # Diagnose step's highlight matches the spec; final step fades to
    # mitigated. Procedures without a highlight_part skip both.
    if spec.highlight_part:
        assert steps[0].client_directives == [
            {"name": "highlight_part",
             "arguments": {"part": spec.highlight_part, "risk": "emergency"}},
        ]
        assert steps[-1].client_directives == [
            {"name": "highlight_part",
             "arguments": {"part": spec.highlight_part, "risk": "mitigated"}},
        ]
    else:
        assert steps[0].client_directives == []
        assert steps[-1].client_directives == []


@pytest.mark.parametrize(
    "procedure_name", sorted(procedures.PROCEDURE_SPECS.keys())
)
def test_every_spec_mutation_runs(procedure_name):
    """The execute step must call spec.mutation, which clears the
    matching anomaly from active_anomalies."""
    spec = procedures.PROCEDURE_SPECS[procedure_name]
    state = ShipState.nominal()
    for key in spec.anomaly_keys:
        state.active_anomalies.append(key)

    _, broadcast = _capture_broadcaster()
    _run(procedures.run_procedure_orchestrator(
        spec, state, broadcast, None, crew_ack_event=_preset_ack_event(),
    ))

    for key in spec.anomaly_keys:
        assert key not in state.active_anomalies, (
            f"{procedure_name} should clear anomaly {key}"
        )


def test_status_snapshot_initial_is_empty():
    procedures.reset_queue_state()
    snap = procedures.status_snapshot()
    assert snap["running"] is None
    assert snap["queued"] == []


def test_run_procedure_queued_serialises_concurrent_calls():
    """Two run_procedure_queued tasks fired concurrently must run
    serially via the orchestrator lock — only one running at a time,
    queue drains in FIFO order."""
    procedures.reset_queue_state()
    state = ShipState.nominal()
    state.active_anomalies.extend(["slow_o2_leak", "cdra_regen_fail"])

    captured, broadcast = _capture_broadcaster()

    # Snapshot the running flag at each broadcast — every step happens
    # under the lock, so we should never see two distinct procedures
    # interleave their step broadcasts.
    running_per_step: list[str] = []

    async def snapshot_broadcast(payload):
        running_per_step.append(procedures._orchestrator_running or "")
        await broadcast(payload)

    seal_spec = procedures.PROCEDURE_SPECS["seal_breach"]
    cdra_spec = procedures.PROCEDURE_SPECS["recover_cdra"]

    async def driver():
        # Fire both in the same event-loop tick so they race for the lock.
        a = asyncio.create_task(procedures.run_procedure_queued(
            seal_spec, state, snapshot_broadcast, None,
            crew_ack_event=_preset_ack_event(),
        ))
        b = asyncio.create_task(procedures.run_procedure_queued(
            cdra_spec, state, snapshot_broadcast, None,
            crew_ack_event=_preset_ack_event(),
        ))
        await asyncio.gather(a, b)

    _run(driver())

    # Lock cleared after both finish.
    assert procedures._orchestrator_running is None
    assert procedures._orchestrator_queue == []

    # The running flag during each broadcast must be one of the two
    # procedures (never both interleaved within the same procedure's
    # step burst). Verify by walking the snapshots and asserting each
    # contiguous run of identical values matches one orchestrator's
    # full step sequence (5 broadcasts for crew_risk=True seal_breach,
    # 4 for crew_risk=False recover_cdra). Order between them isn't
    # guaranteed by asyncio.gather (whichever wins the lock first
    # goes first), but they MUST NOT interleave.
    runs: list[tuple[str, int]] = []
    for r in running_per_step:
        if runs and runs[-1][0] == r:
            runs[-1] = (r, runs[-1][1] + 1)
        else:
            runs.append((r, 1))
    assert len(runs) == 2, f"expected 2 contiguous bursts, got {runs}"
    expected_counts = sorted([5, 4])  # seal_breach=5, recover_cdra=4
    actual_counts = sorted(c for _, c in runs)
    assert actual_counts == expected_counts


def test_all_procedure_lines_covers_every_spec():
    lines = procedures.all_procedure_lines()
    # Every spec contributes 1 canned alert + (3 or 4) lines.
    for spec in procedures.PROCEDURE_SPECS.values():
        assert spec.canned_alert_text in lines
        for line in spec.lines.values():
            if line.strip():
                assert line in lines
