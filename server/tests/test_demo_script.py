"""Tests for the scripted-demo pointer + lookup helpers."""

from __future__ import annotations

import pytest

import demo_script
from tools import dispatch


@pytest.fixture(autouse=True)
def _reset_pointer():
    demo_script.reset()
    yield
    demo_script.reset()


def test_script_indices_are_unique_and_sequential():
    seen = [s.idx for s in demo_script.DEMO_SCRIPT]
    assert seen == sorted(seen)
    assert len(set(seen)) == len(seen)


def test_every_step_has_valid_trigger():
    valid = {"voice", "text"}
    for s in demo_script.DEMO_SCRIPT:
        assert s.trigger in valid or s.trigger.startswith("event:")


def test_step_for_trigger_advances_pointer():
    step0 = demo_script.step_for_trigger("voice")
    assert step0 is not None
    assert step0.idx == 0
    assert demo_script.current_idx() == 1

    step1 = demo_script.step_for_trigger("voice")
    assert step1 is not None
    assert step1.idx == 1
    assert demo_script.current_idx() == 2


def test_step_for_trigger_returns_none_when_exhausted():
    for _ in range(demo_script.total_steps()):
        demo_script.step_for_trigger("voice")
    # Past end — return None, leave pointer at total.
    assert demo_script.step_for_trigger("voice") is None
    assert demo_script.current_idx() == demo_script.total_steps()


def test_step_for_trigger_returns_none_on_trigger_mismatch():
    """If pointer is at a 'voice' step and a 'text' turn arrives (or
    vice-versa), step_for_trigger returns None without advancing — so
    the caller falls through to the LLM path. (Currently the demo
    treats text and voice the same; this test guards against future
    triggers like 'event:rapid_depress' being accidentally consumed by
    a voice turn.)"""
    # Inject a synthetic event step at idx 0 so the test is meaningful
    # regardless of the canonical script's first-step trigger.
    fake = demo_script.DemoStep(
        idx=99, trigger="event:rapid_depress", reply_text="x",
    )
    demo_script.DEMO_SCRIPT.insert(0, fake)
    try:
        demo_script.reset()
        assert demo_script.step_for_trigger("voice") is None
        assert demo_script.current_idx() == 0
    finally:
        demo_script.DEMO_SCRIPT.pop(0)
        demo_script.reset()


def test_jump_to_clamps_into_range():
    demo_script.jump_to(-5)
    assert demo_script.current_idx() == 0
    demo_script.jump_to(999)
    assert demo_script.current_idx() == demo_script.total_steps()


def test_reset_returns_pointer_to_zero():
    demo_script.step_for_trigger("voice")
    demo_script.step_for_trigger("voice")
    assert demo_script.current_idx() > 0
    demo_script.reset()
    assert demo_script.current_idx() == 0


def test_all_reply_texts_skips_empty_replies():
    texts = demo_script.all_reply_texts()
    assert all(t.strip() for t in texts)
    # Every non-empty reply text from the script appears.
    expected = [s.reply_text for s in demo_script.DEMO_SCRIPT if s.reply_text.strip()]
    assert texts == expected


def test_script_function_calls_are_dispatchable():
    """Every tool call in the script must validate against the live
    TOOL_SPECS — guards against the script drifting from the registry."""
    for step in demo_script.DEMO_SCRIPT:
        if not step.function_calls:
            continue
        result = dispatch(list(step.function_calls))
        # No failed calls — all schemas validated.
        assert result.failed_calls == [], (
            f"step {step.idx} ({step.notes}) has invalid tool calls: "
            f"{result.failed_calls}"
        )
