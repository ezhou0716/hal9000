"""Text-to-speech. Primary: voice/hal_tts.py (Kokoro ONNX).
Fallback: macOS `say` if the Kokoro import fails.

Pre-rendered cache: `prerender_canned_audio()` walks every fixed
HAL-spoken line in the system at startup (orchestrator steps, demo
script replies, threshold rule canned texts, tool ack templates,
operator scenario texts) and Piper-synthesises them once. Subsequent
`synth_wav_base64(text)` calls return the cached WAV instantly,
removing Piper from the per-turn critical path entirely. Cache misses
fall through to live synthesis.
"""

from __future__ import annotations

import base64
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_VOICE_DIR = Path(__file__).resolve().parent.parent / "voice"
if str(_VOICE_DIR) not in sys.path:
    sys.path.insert(0, str(_VOICE_DIR))

_hal_tts = None
try:
    import hal_tts as _hal_tts  # type: ignore
except Exception as e:  # noqa: BLE001
    print(f"[tts] Kokoro TTS unavailable ({e}); falling back to macOS say.", flush=True)

_FALLBACK_VOICE = "Daniel"
_FALLBACK_SAMPLE_RATE = 22050


def _say_bytes(text: str) -> bytes | None:
    if not text.strip() or not shutil.which("say"):
        return None
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        path = Path(tmp.name)
    try:
        subprocess.run(
            [
                "say",
                "-v", _FALLBACK_VOICE,
                "--file-format=WAVE",
                f"--data-format=LEI16@{_FALLBACK_SAMPLE_RATE}",
                "-o", str(path),
                text,
            ],
            check=True,
        )
        return path.read_bytes()
    except subprocess.CalledProcessError:
        return None
    finally:
        path.unlink(missing_ok=True)


def synth_wav_bytes(text: str) -> bytes | None:
    if not text.strip():
        return None
    if _hal_tts is not None:
        try:
            return _hal_tts.synthesize_wav_bytes(text)
        except Exception as e:  # noqa: BLE001
            print(f"[tts] hal_tts failed: {e}; falling back to macOS say", flush=True)
    return _say_bytes(text)


def synth_wav_base64(text: str) -> str | None:
    cached = _AUDIO_CACHE.get(text)
    if cached is not None:
        return cached
    data = synth_wav_bytes(text)
    return base64.b64encode(data).decode("ascii") if data else None


# Module-level cache of pre-rendered base64 WAVs keyed by exact text.
# Populated by `prerender_canned_audio` at server startup. Lookups
# happen via `synth_wav_base64` above so callers get cache benefits
# transparently.
_AUDIO_CACHE: dict[str, str] = {}


def prerender_canned_audio(texts: list[str]) -> int:
    """Synthesize and cache audio for every text in `texts`. Returns
    the number of NEW entries added (skips texts already cached and
    skips empty / whitespace-only entries). Safe to call multiple
    times — duplicate texts only synth once.

    Synth runs serially. For ~30 short lines on Piper this is ~3-5 s
    of one-time startup cost in exchange for permanently zero per-turn
    TTS latency on those lines.
    """
    added = 0
    for text in texts:
        if not text or not text.strip():
            continue
        if text in _AUDIO_CACHE:
            continue
        data = synth_wav_bytes(text)
        if data is None:
            continue
        _AUDIO_CACHE[text] = base64.b64encode(data).decode("ascii")
        added += 1
    return added


def cached_audio_count() -> int:
    return len(_AUDIO_CACHE)
