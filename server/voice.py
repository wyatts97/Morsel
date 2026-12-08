"""Speech-to-text for the web app's mic, using faster-whisper on this machine.

The model loads in the background when the server starts (the first run downloads it, ~150 MB for base.en),
so the first voice message isn't slow.
"""
import io
import logging
import threading
import time

from . import config

log = logging.getLogger("morsel.voice")

# Nudges Whisper towards food words and brand names instead of similar-sounding everyday words.
FOOD_PROMPT = ("Food log. I had two scrambled eggs, sourdough toast with butter, a Chipotle chicken burrito bowl, "
               "Greek yogurt, a protein shake, oatmeal, a Diet Coke. Weighed 182.4 pounds.")

_model = None
_error: str | None = None
_vad_ok = True
_lock = threading.Lock()


def enabled() -> bool:
    return bool(config.WHISPER_MODEL)


def status() -> str:
    if not enabled():
        return "off"
    if _model is not None:
        return "ready"
    return "error" if _error else "loading"


def _load():
    global _model, _error
    with _lock:
        if _model is not None:
            return _model
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            _error = "faster-whisper isn't installed (pip install -r requirements.txt)"
            raise RuntimeError(_error)
        try:
            log.info("Loading Whisper model %s…", config.WHISPER_MODEL)
            try:
                _model = WhisperModel(config.WHISPER_MODEL, device=config.WHISPER_DEVICE, compute_type="int8")
            except Exception:
                if config.WHISPER_DEVICE == "cpu":
                    raise
                # "auto" can pick a GPU whose CUDA libraries aren't installed; CPU always works.
                log.info("Falling back to CPU for Whisper")
                _model = WhisperModel(config.WHISPER_MODEL, device="cpu", compute_type="int8")
            _error = None
            log.info("Whisper ready")
        except Exception as e:
            _error = str(e)
            log.error("Couldn't load Whisper model: %s", e)
            raise RuntimeError(f"couldn't load the speech model: {e}")
        return _model


def preload() -> None:
    if enabled():
        threading.Thread(target=lambda: _safe_load(), daemon=True, name="whisper-preload").start()


def _safe_load():
    try:
        _load()
    except RuntimeError:
        pass


def _decode(data: bytes):
    """Any recording format (iPhone m4a/AAC, Chrome webm/Opus, wav…) -> 16 kHz mono float32 samples.

    Done here rather than by faster-whisper, whose own decoder breaks with newer PyAV releases.
    """
    import av
    import numpy as np

    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    chunks = []
    with av.open(io.BytesIO(data), mode="r") as container:
        for frame in container.decode(audio=0):
            frame.pts = None
            for f in resampler.resample(frame):
                chunks.append(f.to_ndarray())
        for f in resampler.resample(None):
            chunks.append(f.to_ndarray())
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks, axis=1).flatten().astype(np.float32) / 32768.0


def transcribe(data: bytes) -> str:
    model = _load()
    started = time.perf_counter()
    audio = _decode(data)
    if audio.size < 16000 * 0.3:  # under 0.3 s: nothing to hear
        return ""
    text = _transcribe(model, audio)
    log.info("Transcribed %.1f s of audio in %.1f s", audio.size / 16000, time.perf_counter() - started)
    return text


def _transcribe(model, audio) -> str:
    global _vad_ok
    opts = dict(language="en", beam_size=config.WHISPER_BEAM_SIZE, initial_prompt=FOOD_PROMPT,
                condition_on_previous_text=False, without_timestamps=True)
    if _vad_ok:
        try:
            segments, _ = model.transcribe(audio, vad_filter=True, **opts)
            return _join(segments)
        except (RuntimeError, ImportError) as e:
            # The voice-activity filter needs onnxruntime, which can fail to load on some Windows setups.
            # It only trims silence, and the app already stops recording when you pause, so carry on without it.
            log.warning("Voice-activity filter unavailable, transcribing without it: %s", e)
            _vad_ok = False
    segments, _ = model.transcribe(audio, vad_filter=False, **opts)
    return _join(segments)


def _join(segments) -> str:
    text = " ".join(seg.text.strip() for seg in segments).strip()
    # Whisper's classic hallucination on near-silent audio.
    return "" if text.lower().strip(" .!") in ("thank you", "thanks for watching", "you") else text
