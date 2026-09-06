"""Cloud TTS (Gemini voices) synthesis + ffmpeg post-processing (speed, padding, concat).

Engine note (Sep 2026): qwen is gone from this app — every clip is now spoken
by the same two Gemini voices the phone app uses, **Aoede** (female) and
**Charon** (male), through Cloud Text-to-Speech (see gemini_tts.py).

That also retired the anti-clip filler this module used to need. qwen-tts
truncated the last syllable of a short input, so a throwaway phrase was
appended and cut back off at the silence. Cloud TTS is a speech API, not a
chat model: it says a bare word correctly, so a clip now only needs its
leading silence trimmed.
"""

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import gemini_tts
from gemini_tts import GeminiTTSError

MODEL_DEFAULT = gemini_tts.MODEL_DEFAULT
FEMALE_VOICES = [gemini_tts.VOICE_FEMALE]
MALE_VOICES = [gemini_tts.VOICE_MALE]

# Cloud TTS pads roughly 0.2s of silence in front of every clip.
LEAD_SILENCE_DB = "-40dB"


class TTSError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _require_ffmpeg() -> None:
    if not shutil.which("ffmpeg"):
        raise TTSError("ffmpeg not installed on server")


def synthesize_raw(text: str, voice: str, model: str, api_key: str = "") -> bytes:
    """One Cloud TTS call. Returns WAV bytes. `api_key` is accepted and ignored:
    this API takes a service account, and rejects keys outright."""
    try:
        return gemini_tts.synthesize(text, voice=voice, model=model)
    except GeminiTTSError as e:
        raise TTSError(str(e), status_code=e.status_code)


def synthesize_with_retry(
    text: str,
    voice: str,
    model: str,
    api_key: str = "",
    max_retries: int = 4,
    rate_limit_backoff: int = 20,
) -> bytes:
    # gemini_tts already paces its own 429s; this stays as the outer net for
    # anything that slips through a whole attempt cycle.
    other_attempt = 0
    while True:
        try:
            return synthesize_raw(text, voice, model, api_key)
        except TTSError as e:
            if e.status_code in (400, 401, 403, 404):
                raise
            other_attempt += 1
            if other_attempt >= max_retries:
                raise
            time.sleep(rate_limit_backoff if e.status_code == 429 else 2 * other_attempt)


def synthesize_piece_mp3(
    text: str,
    voice: str,
    model: str,
    speed: float = 1.0,
    tail_pad_seconds: float = 0.3,
    bitrate: str = "192k",
) -> bytes:
    """Synthesize one text piece: trim the leading silence, apply speed + pad."""
    _require_ffmpeg()
    wav_bytes = synthesize_with_retry(text, voice, model)

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as src, \
         tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as dst:
        src_path, dst_path = Path(src.name), Path(dst.name)
        src.write(wav_bytes)
    try:
        cmd = ["ffmpeg", "-loglevel", "error", "-y", "-i", str(src_path)]
        # Trim the ~0.2s Cloud TTS leaves in front, then speed, then pad. Order
        # matters: padding before atempo would be stretched along with the word.
        filters = [f"silenceremove=start_periods=1:start_threshold={LEAD_SILENCE_DB}:start_silence=0.02"]
        if abs(speed - 1.0) > 1e-3:
            filters.append(f"atempo={speed}")
        if tail_pad_seconds > 0:
            filters.append(f"apad=pad_dur={tail_pad_seconds}")
        cmd += ["-af", ",".join(filters)]
        cmd += ["-ab", bitrate, str(dst_path)]
        subprocess.run(cmd, check=True)
        return dst_path.read_bytes()
    finally:
        src_path.unlink(missing_ok=True)
        dst_path.unlink(missing_ok=True)


def _silence_mp3(duration_seconds: float, bitrate: str = "192k") -> bytes:
    _require_ffmpeg()
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as dst:
        dst_path = Path(dst.name)
    try:
        subprocess.run(
            [
                "ffmpeg", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i",
                f"anullsrc=channel_layout=mono:sample_rate=24000",
                "-t", f"{duration_seconds}",
                "-ab", bitrate, str(dst_path),
            ],
            check=True,
        )
        return dst_path.read_bytes()
    finally:
        dst_path.unlink(missing_ok=True)


def concat_mp3(segments: list[bytes], bitrate: str = "192k") -> bytes:
    """Concat multiple MP3 segments into one."""
    _require_ffmpeg()
    if len(segments) == 1:
        return segments[0]
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        list_path = tmp_dir / "list.txt"
        paths = []
        for i, seg in enumerate(segments):
            p = tmp_dir / f"seg_{i:03d}.mp3"
            p.write_bytes(seg)
            paths.append(p)
        list_path.write_text("\n".join(f"file '{p}'" for p in paths))
        out_path = tmp_dir / "out.mp3"
        subprocess.run(
            [
                "ffmpeg", "-loglevel", "error", "-y",
                "-f", "concat", "-safe", "0", "-i", str(list_path),
                "-c:a", "libmp3lame", "-ab", bitrate, str(out_path),
            ],
            check=True,
        )
        return out_path.read_bytes()


def build_segment(
    pieces: list[tuple[str, str]],
    model: str,
    speed: float,
    gap_between_speakers: float,
    repeat: int = 1,
    gap_between_repeats: float = 1.0,
    tail_pad: float = 0.3,
) -> bytes:
    """Build a single MP3 by synthesizing each (text, voice) piece, joining with gaps,
    and repeating the whole joined clip `repeat` times separated by gap_between_repeats.
    """
    rendered = []
    for text, voice in pieces:
        if not text.strip():
            continue
        mp3 = synthesize_piece_mp3(
            text, voice, model,
            speed=speed, tail_pad_seconds=tail_pad,
        )
        rendered.append(mp3)

    if not rendered:
        raise TTSError("no non-empty pieces to render")

    # Interleave speaker gaps
    single_run: list[bytes] = []
    for i, mp3 in enumerate(rendered):
        if i > 0 and gap_between_speakers > 0:
            single_run.append(_silence_mp3(gap_between_speakers))
        single_run.append(mp3)
    single = concat_mp3(single_run)

    # Repeat whole run
    if repeat <= 1:
        return single
    runs: list[bytes] = []
    for i in range(repeat):
        if i > 0 and gap_between_repeats > 0:
            runs.append(_silence_mp3(gap_between_repeats))
        runs.append(single)
    return concat_mp3(runs)
