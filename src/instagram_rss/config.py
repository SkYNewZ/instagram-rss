import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

ACCOUNT_RE = re.compile(r"[A-Za-z0-9._]{1,30}")
MEDIA_TYPES = frozenset({"video", "image"})
GLOBAL_FEED = "all"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    accounts: tuple[str, ...]
    rsshub_url: str
    transcribe_base_url: str
    transcribe_api_key: str
    transcribe_model: str
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    summary_language: str
    media_types: frozenset[str]
    poll_interval: int
    backfill: int
    feed_size: int
    data_dir: Path
    port: int


def _split(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name) or str(default)
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if value < 1:
        raise ConfigError(f"{name} must be >= 1, got {value}")
    return value


def load(env: Mapping[str, str]) -> Config:
    missing = [name for name in ("ACCOUNTS", "TRANSCRIBE_API_KEY", "LLM_API_KEY") if not env.get(name)]
    if missing:
        raise ConfigError(f"missing required env vars: {', '.join(missing)}")
    accounts = tuple(dict.fromkeys(a.lower() for a in _split(env["ACCOUNTS"])))
    invalid = [a for a in accounts if not ACCOUNT_RE.fullmatch(a) or a == GLOBAL_FEED]
    if invalid:
        raise ConfigError(f"invalid Instagram account names: {', '.join(invalid)}")
    media_types = frozenset(t.lower() for t in _split(env.get("MEDIA_TYPES") or "video"))
    if not media_types or not media_types <= MEDIA_TYPES:
        raise ConfigError(f"MEDIA_TYPES must be a subset of {sorted(MEDIA_TYPES)}")
    return Config(
        accounts=accounts,
        rsshub_url=(env.get("RSSHUB_URL") or "http://rsshub:1200").rstrip("/"),
        transcribe_base_url=(env.get("TRANSCRIBE_BASE_URL") or "https://api.groq.com/openai/v1").rstrip("/"),
        transcribe_api_key=env["TRANSCRIBE_API_KEY"],
        transcribe_model=env.get("TRANSCRIBE_MODEL") or "whisper-large-v3-turbo",
        llm_base_url=(env.get("LLM_BASE_URL") or "https://api.deepseek.com").rstrip("/"),
        llm_api_key=env["LLM_API_KEY"],
        llm_model=env.get("LLM_MODEL") or "deepseek-flash",
        summary_language=env.get("SUMMARY_LANGUAGE") or "fr",
        media_types=media_types,
        poll_interval=_int(env, "POLL_INTERVAL", 7200),
        backfill=_int(env, "BACKFILL", 5),
        feed_size=_int(env, "FEED_SIZE", 20),
        data_dir=Path(env.get("DATA_DIR") or "/data"),
        port=_int(env, "PORT", 8080),
    )
