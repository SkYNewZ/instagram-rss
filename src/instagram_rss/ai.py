import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from instagram_rss import media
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


@dataclass(frozen=True)
class Call:
    engine: str
    base_url: str
    model: str
    status: str
    units: dict[str, Any] = field(default_factory=dict)
    rate_limits: dict[str, str] = field(default_factory=dict)


type Record = Callable[[Call], None]


def rate_limit_headers(response: httpx.Response) -> dict[str, str]:
    return {k: v for k, v in response.headers.items() if k.startswith("x-ratelimit-")}


def post_with_retry(
    client: httpx.Client, url: str, on_retry: Callable[[httpx.Response], None] = lambda _: None, **kwargs: Any
) -> httpx.Response:
    for attempt in range(RATE_LIMIT_RETRIES):
        response = client.post(url, **kwargs)
        if response.status_code != 429 or attempt == RATE_LIMIT_RETRIES - 1:
            break
        on_retry(response)
        retry_after = response.headers.get("retry-after", "")
        time.sleep(min(float(retry_after) if retry_after.isdigit() else 2.0**attempt, 60))
    response.raise_for_status()
    return response


def post_recorded(client: httpx.Client, url: str, record: Record, call: Call, **kwargs: Any) -> httpx.Response:
    def retried(response: httpx.Response) -> None:
        record(Call(call.engine, call.base_url, call.model, "429_retried", rate_limits=rate_limit_headers(response)))

    try:
        return post_with_retry(client, url, retried, **kwargs)
    except httpx.HTTPStatusError as err:
        units = {"http_status": err.response.status_code}
        record(Call(call.engine, call.base_url, call.model, "error", units, rate_limit_headers(err.response)))
        raise


def transcribe(client: httpx.Client, cfg: Config, audio: Path, record: Record) -> str:
    call = Call("transcription", cfg.transcribe_base_url, cfg.transcribe_model, "ok")
    seconds = media.audio_seconds(audio)
    response = post_recorded(
        client,
        f"{cfg.transcribe_base_url}/audio/transcriptions",
        record,
        call,
        headers={"Authorization": f"Bearer {cfg.transcribe_api_key}"},
        data={"model": cfg.transcribe_model},
        files={"file": (audio.name, audio.read_bytes(), "audio/mpeg")},
    )
    record(Call(call.engine, call.base_url, call.model, "ok", {"audio_seconds": seconds}, rate_limit_headers(response)))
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


def summarize(client: httpx.Client, cfg: Config, caption: str, transcript: str, record: Record) -> Summary:
    call = Call("summary", cfg.llm_base_url, cfg.llm_model, "ok")
    response = post_recorded(
        client,
        f"{cfg.llm_base_url}/chat/completions",
        record,
        call,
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
    usage: dict[str, Any] = {}
    limits = rate_limit_headers(response)
    try:
        body = response.json()
        usage = body.get("usage") or {}
        choice = body["choices"][0]
        if choice.get("finish_reason") == "length":
            raise SummaryError(f"summary cut at max_tokens={MAX_TOKENS}; the model reasons longer than that")
        summary = parse_summary(choice["message"]["content"] or "")
    except Exception:
        record(Call(call.engine, call.base_url, call.model, "summary_error", usage, limits))
        raise
    record(Call(call.engine, call.base_url, call.model, "ok", usage, limits))
    return summary
