"""Scripted interactive demo for the stage performance.

When DEMO_MODE is on, every voice/text turn advances a pointer through
DEMO_SCRIPT and returns that step's canned response — no cloud LLM
call, no local Gemma, no RAG. The crew can ad-lib whatever they want
into the mic; the script advances by turn-arrival, not by content.

Pre-rendered audio for every reply text is populated by
`tts.prerender_canned_audio` at server startup. Step lookup is O(1);
audio retrieval is dict lookup. End-to-end voice-turn latency in demo
mode is dominated by the network round-trip, not by inference.

The /ops panel exposes runtime control:
    POST /api/demo/enable       — turn on, reset pointer
    POST /api/demo/disable      — turn off
    POST /api/demo/advance {idx?} — set pointer (default current+1)
    POST /api/demo/reset        — pointer back to 0
    GET  /api/demo/status       — current state for the operator HUD

When DEMO_MODE is off OR the script is exhausted past the last step,
`step_for_trigger` returns None so the caller falls through to the
normal cloud LLM path.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class DemoStep:
    idx: int
    trigger: str                # "voice" | "text" | "event:<name>"
    reply_text: str             # "" if pure tool-call (uses tool ack instead)
    function_calls: list[dict] = field(default_factory=list)
    notes: str = ""             # presenter cue rendered in /ops UI


# The arc the user is performing on stage:
#   0. (User narration only — no Space press)
#   1. Voice turn — HAL intro: name, purpose, crew
#   2. Voice turn — HAL switches to exterior view
#   (User narration of exterior — no Space press)
#   3. Voice turn — HAL switches back to interior
#   (Operator clicks Class 1 → Rapid Depress on /ops; orchestrator runs)
DEMO_SCRIPT: list[DemoStep] = [
    DemoStep(
        idx=0,
        trigger="voice",
        reply_text=(
            "Good morning, crew. Hal nine thousand on-line. "
            "All systems nominal."
        ),
        notes="HAL intro. Crew presses Space + says anything (audio decorative).",
    ),
    DemoStep(
        idx=1,
        trigger="voice",
        reply_text="Bringing up the exterior view.",
        function_calls=[{"name": "set_view", "arguments": {"view": "exterior"}}],
        notes="Crew asks 'show me outside'. Stay on exterior; emergency fires from /ops next.",
    ),
]


# Module-level pointer. Manipulated by step_for_trigger / reset / jump_to.
# Kept here (not on `state`) because the script is a per-process constant
# and re-importing the module is fine.
_current_idx: int = 0


def current_idx() -> int:
    return _current_idx


def total_steps() -> int:
    return len(DEMO_SCRIPT)


def current_step() -> DemoStep | None:
    if 0 <= _current_idx < len(DEMO_SCRIPT):
        return DEMO_SCRIPT[_current_idx]
    return None


def step_for_trigger(trigger: str) -> DemoStep | None:
    """Look up the step at the current pointer position, validate the
    trigger matches, and advance the pointer. Returns None if pointer
    is past the end OR the next step's trigger doesn't match — caller
    should fall through to the LLM path.

    `voice` and `text` triggers are treated as equivalent — both
    represent "any user input turn", and the demo should advance
    regardless of which channel the crew used. event:* triggers stay
    strict (they're explicit operator-fired actions).
    """
    global _current_idx
    if _current_idx >= len(DEMO_SCRIPT):
        return None
    step = DEMO_SCRIPT[_current_idx]
    user_input = trigger in ("voice", "text")
    step_user_input = step.trigger in ("voice", "text")
    if user_input and step_user_input:
        # Match — voice/text are interchangeable.
        pass
    elif step.trigger != trigger:
        return None
    _current_idx += 1
    return step


def reset() -> None:
    global _current_idx
    _current_idx = 0


def jump_to(idx: int) -> None:
    """Set the pointer to `idx`. Clamped to [0, total]."""
    global _current_idx
    _current_idx = max(0, min(idx, len(DEMO_SCRIPT)))


def all_reply_texts() -> list[str]:
    """All script reply texts that should be pre-rendered as audio."""
    return [s.reply_text for s in DEMO_SCRIPT if s.reply_text.strip()]
