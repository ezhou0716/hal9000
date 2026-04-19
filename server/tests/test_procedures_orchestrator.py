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
