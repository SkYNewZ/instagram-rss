from pathlib import Path

import pytest
from shared import GROQ_SECONDS

from instagram_rss import media


@pytest.fixture
def fake_audio(monkeypatch):
    def extract(url: str, out: Path) -> Path:
        out.write_bytes(b"mp3")
        return out

    monkeypatch.setattr(media, "extract_audio", extract)
    monkeypatch.setattr(media, "audio_seconds", lambda _: GROQ_SECONDS)
