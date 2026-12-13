import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from instagram_rss.config import Config

SYSTEM_PROMPT = """You summarize short Instagram videos for an RSS feed.
The reader does not watch the video: tell them the subject, the author's opinion and the context.
Write in the language with ISO code "{language}".
Reply with json only, in exactly this shape:
{{"title": "subject of the post in under 12 words", "bullets": ["3 to 5 short sentences: what is said, the opinion, the context"], "tags": ["2 to 4 lowercase theme tags"]}}"""


# Room for reasoning models (deepseek-flash, gpt-oss) whose thinking tokens count against the cap.
MAX_TOKENS = 4000
RATE_LIMIT_RETRIES = 4


class SummaryError(ValueError):
    pass


@dataclass(frozen=True)
class Summary:
    title: str
    bullets: tuple[str, ...]
    tags: tuple[str, ...]


def post_with_retry(client: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
    for attempt in range(RATE_LIMIT_RETRIES):
        response = client.post(url, **kwargs)
        if response.status_code != 429 or attempt == RATE_LIMIT_RETRIES - 1:
            break
        retry_after = response.headers.get("retry-after", "")
        time.sleep(min(float(retry_after) if retry_after.isdigit() else 2.0**attempt, 60))
    response.raise_for_status()
    return response


def transcribe(client: httpx.Client, cfg: Config, audio: Path) -> str:
    response = post_with_retry(
        client,
        f"{cfg.transcribe_base_url}/audio/transcriptions",
        headers={"Authorization": f"Bearer {cfg.transcribe_api_key}"},
        data={"model": cfg.transcribe_model},
        files={"file": (audio.name, audio.read_bytes(), "audio/mpeg")},
    )
    return str(response.json().get("text") or "").strip()


def build_user_message(caption: str, transcript: str) -> str:
    return f"Post caption:\n{caption.strip() or '(none)'}\n\nVideo transcript:\n{transcript.strip() or '(no speech)'}"


def parse_summary(content: str) -> Summary:
    try:
        data = json.loads(content)
    except json.JSONDecodeError as err:
        raise SummaryError(f"summary is not JSON: {content[:200]!r}") from err
    if not isinstance(data, dict):
        raise SummaryError("summary JSON is not an object")
    title = data.get("title")
    bullets = data.get("bullets")
    tags = data.get("tags", [])
    if not isinstance(title, str) or not title.strip():
        raise SummaryError("summary has no title")
    if not isinstance(bullets, list) or not bullets or not all(isinstance(b, str) and b.strip() for b in bullets):
        raise SummaryError("summary bullets must be a non-empty list of strings")
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise SummaryError("summary tags must be a list of strings")
    return Summary(
        title=title.strip(),
        bullets=tuple(b.strip() for b in bullets[:5]),
        tags=tuple(dict.fromkeys(t.strip().lower() for t in tags if t.strip()))[:4],
    )


def summarize(client: httpx.Client, cfg: Config, caption: str, transcript: str) -> Summary:
    response = post_with_retry(
        client,
        f"{cfg.llm_base_url}/chat/completions",
        headers={"Authorization": f"Bearer {cfg.llm_api_key}"},
        json={
            "model": cfg.llm_model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT.format(language=cfg.summary_language)},
                {"role": "user", "content": build_user_message(caption, transcript)},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": MAX_TOKENS,
            "temperature": 0.2,
        },
    )
    choice = response.json()["choices"][0]
    if choice.get("finish_reason") == "length":
        raise SummaryError(f"summary cut at max_tokens={MAX_TOKENS}; the model reasons longer than that")
    return parse_summary(choice["message"]["content"] or "")
