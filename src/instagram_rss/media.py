import subprocess
from pathlib import Path

MAX_AUDIO_BYTES = 24_000_000


class MediaError(RuntimeError):
    pass


def extract_audio(video_url: str, out: Path, timeout: float = 300) -> Path:
    # Mono 16 kHz 64 kbps mp3 (~480 kB/min): the shape the watch skill sends to Whisper APIs.
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", video_url,
           "-vn", "-acodec", "libmp3lame", "-ar", "16000", "-ac", "1", "-b:a", "64k", str(out)]  # fmt: skip
    # argv list without a shell: the URL cannot inject a command.
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603
    if result.returncode != 0:
        raise MediaError(f"ffmpeg failed: {result.stderr.strip()[-300:]}")
    size = out.stat().st_size if out.exists() else 0
    if size == 0:
        raise MediaError("ffmpeg produced no audio")
    if size > MAX_AUDIO_BYTES:
        # shortcut: no chunking, reels are minutes long; split the audio if long videos must be supported.
        raise MediaError(f"audio is {size} bytes, over the {MAX_AUDIO_BYTES}-byte upload limit")
    return out
