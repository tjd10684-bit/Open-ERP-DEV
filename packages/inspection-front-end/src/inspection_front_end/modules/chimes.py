"""Short system sounds used for inspection outcomes."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import sys
import wave


CHIME_ASSETS = {
    "characteristic_pass": "characteristic_pass.wav",
    "part_complete": "part_complete.wav",
    "failure": "inspection_fail.wav",
}
_player = ThreadPoolExecutor(max_workers=1, thread_name_prefix="inspection-chime")
_LEAD_IN_SECONDS = 0.75
_TAIL_SECONDS = 0.15


@lru_cache(maxsize=len(CHIME_ASSETS))
def _playback_data(sound_path: Path) -> bytes:
    # Short cues can finish before an idle Bluetooth output starts delivering audio.
    try:
        with wave.open(str(sound_path), "rb") as source:
            parameters = source.getparams()
            frames = source.readframes(parameters.nframes)
    except (wave.Error, EOFError) as error:
        raise ValueError(f"Invalid inspection chime WAV: {sound_path}: {error}") from error
    expected_bytes = parameters.nframes * parameters.nchannels * parameters.sampwidth
    if len(frames) != expected_bytes:
        raise ValueError(f"Incomplete inspection chime WAV: {sound_path}")
    if parameters.comptype != "NONE":
        raise ValueError(f"Inspection chime must use uncompressed PCM: {sound_path}")
    silence_sample = b"\x80" if parameters.sampwidth == 1 else bytes(parameters.sampwidth)
    silence_frame = silence_sample * parameters.nchannels
    stream = BytesIO()
    with wave.open(stream, "wb") as destination:
        destination.setparams(parameters)
        destination.writeframes(
            silence_frame * round(parameters.framerate * _LEAD_IN_SECONDS)
            + frames
            + silence_frame * round(parameters.framerate * _TAIL_SECONDS)
        )
    return stream.getvalue()


def _play_sound(sound_path: Path) -> None:
    import winsound

    if not sound_path.is_file():
        raise FileNotFoundError(f"Inspection chime not found: {sound_path}")
    # SND_SYNC was removed from the winsound module in Python 3.13; synchronous
    # playback is the default when neither SND_ASYNC nor SND_NOWAIT is set.
    flags = winsound.SND_MEMORY | winsound.SND_NODEFAULT
    flags |= getattr(winsound, "SND_SYNC", 0)
    winsound.PlaySound(_playback_data(sound_path), flags)


def play_inspection_chime(outcome: str, fallback=None) -> Future[None] | None:
    """Queue Windows sounds in order without blocking Tk; return their playback result."""
    try:
        asset_name = CHIME_ASSETS[outcome]
    except KeyError as exc:
        raise ValueError(f"Unsupported inspection chime outcome: {outcome}") from exc

    if sys.platform == "win32":
        sound_path = Path(__file__).resolve().parent.parent / "assets" / asset_name
        return _player.submit(_play_sound, sound_path)
    elif fallback is not None:
        fallback()
    return None
