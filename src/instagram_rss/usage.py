import itertools
import json
import logging
import sqlite3
import statistics
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from instagram_rss import store
from instagram_rss.ai import Call, Record
from instagram_rss.config import Config

logger = logging.getLogger("instagram_rss")

PROVIDERS = {"api.groq.com": "groq", "api.deepseek.com": "deepseek"}

GROQ_SOURCE = "https://console.groq.com/docs/speech-to-text"
DEEPSEEK_SOURCE = "https://api-docs.deepseek.com/quick_start/pricing"
PRICES_READ_ON = "2026-12-13"
# USD per hour of audio, read 2026-12-13 from https://console.groq.com/docs/speech-to-text
GROQ_USD_PER_HOUR = {"whisper-large-v3-turbo": 0.04, "whisper-large-v3": 0.111}
# Read 2026-12-13 from https://console.groq.com/docs/speech-to-text: shorter requests are billed 10 s.
GROQ_MIN_BILLED_SECONDS = 10.0
# Peak USD per 1M tokens (cache hit, cache miss, output), read 2026-12-13 from https://api-docs.deepseek.com/quick_start/pricing
DEEPSEEK_PEAK_USD_PER_M = {
    "deepseek-v4-pro": (0.044, 1.32, 3.96),
    "deepseek-flash": (0.006, 0.3, 1.2),
    "deepseek-v4-flash": (0.006, 0.3, 1.2),  # legacy name, "billed at the Flash price" (same page, footnote 1)
}
# Off-peak is half of peak; peak is 01-04 and 06-10 UTC Monday to Friday, from https://api-docs.deepseek.com/quick_start/pricing
DEEPSEEK_PEAK_HOURS = frozenset({1, 2, 3, 6, 7, 8, 9})

PRICING_LIMITS = [
    "Costs are list prices: a Groq free-plan account pays nothing for them.",
    "DeepSeek peak hours ignore Chinese public holidays, billed off-peak by DeepSeek: those days are overestimated.",
    "DeepSeek reasoning_tokens are part of completion_tokens (checked on a recorded reply) and billed as output.",
    "Groq bills at least 10 s per request; rounding above that is undocumented, the exact ffprobe duration is used.",
    "Groq sends no remaining audio-seconds headers (ASH/ASD); DeepSeek sends no rate-limit headers.",
    "A model or host missing from the price table gets cost_usd null, never a guessed price.",
]
PROVIDER_USAGE_API = {"deepseek": "GET /user/balance", "groq": None}
WINDOWS = {"last_24h": timedelta(days=1), "last_7d": timedelta(days=7)}


def provider_of(base_url: str) -> str:
    host = httpx.URL(base_url).host
    return PROVIDERS.get(host, host)


def is_peak(ts: datetime) -> bool:
    ts = ts.astimezone(UTC)
    return ts.weekday() < 5 and ts.hour in DEEPSEEK_PEAK_HOURS


def price(provider: str, call: Call, ts: datetime) -> float | None:
    if call.status not in ("ok", "summary_error"):
        return 0.0
    u = call.units
    if provider == "groq" and call.model in GROQ_USD_PER_HOUR and "audio_seconds" in u:
        return max(u["audio_seconds"], GROQ_MIN_BILLED_SECONDS) / 3600 * GROQ_USD_PER_HOUR[call.model]
    tokens = ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "completion_tokens")
    if provider == "deepseek" and call.model in DEEPSEEK_PEAK_USD_PER_M and all(k in u for k in tokens):
        hit, miss, out = DEEPSEEK_PEAK_USD_PER_M[call.model]
        peak = (u["prompt_cache_hit_tokens"] * hit + u["prompt_cache_miss_tokens"] * miss
                + u["completion_tokens"] * out) / 1e6  # fmt: skip
        return peak if is_peak(ts) else peak / 2
    return None


def recorder(db: sqlite3.Connection, account: str, post_id: str) -> Record:
    def record(call: Call) -> None:
        ts = datetime.now(UTC)
        provider = provider_of(call.base_url)
        try:
            store.save_call(db, ts, provider, account, post_id, call, price(provider, call, ts))
        except Exception:
            logger.exception("AI call of %s/%s not recorded", account, post_id)

    return record


def poll_balance(cfg: Config, client: httpx.Client, db: sqlite3.Connection) -> None:
    if provider_of(cfg.llm_base_url) != "deepseek":
        return
    try:
        response = client.get(
            f"{cfg.llm_base_url}/user/balance", headers={"Authorization": f"Bearer {cfg.llm_api_key}"}, timeout=30
        )
        response.raise_for_status()
        store.save_balance(db, datetime.now(UTC), response.json())
    except Exception:
        logger.exception("DeepSeek balance not read this cycle")


def _cost(db: sqlite3.Connection, provider: str, since: datetime, until: datetime, extra: str = "") -> float:
    (total,) = db.execute(
        f"SELECT COALESCE(SUM(cost_usd), 0) FROM ai_calls WHERE provider = ? AND ts >= ? AND ts < ? {extra}",  # noqa: S608 - extra is a constant clause
        (provider, since.isoformat(), until.isoformat()),
    ).fetchone()
    return total


def _published(db: sqlite3.Connection, since: datetime) -> int:
    (count,) = db.execute(
        "SELECT COUNT(*) FROM posts WHERE status = 'done' AND updated_at >= ?", (since.isoformat(),)
    ).fetchone()
    return count


def spike(db: sqlite3.Connection, provider: str, now: datetime) -> bool | None:
    (first,) = db.execute("SELECT MIN(ts) FROM ai_calls WHERE provider = ?", (provider,)).fetchone()
    if first is None or datetime.fromisoformat(first) > now - timedelta(days=8):
        return None
    day = timedelta(days=1)
    previous = [_cost(db, provider, now - (k + 1) * day, now - k * day) for k in range(1, 8)]
    return _cost(db, provider, now - day, now) > 2 * statistics.median(previous)


def _rate_limits(db: sqlite3.Connection, provider: str) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT ts, rate_limits FROM ai_calls WHERE provider = ? AND rate_limits != '{}' ORDER BY ts DESC LIMIT 1",
        (provider,),
    ).fetchone()
    return None if row is None else {"seen_at": row[0], "headers": json.loads(row[1])}


def balance_drop(db: sqlite3.Connection, since: datetime) -> dict[str, Any] | None:
    rows = db.execute(
        "SELECT ts, total FROM balances WHERE currency = 'USD' AND ts >= ? ORDER BY ts", (since.isoformat(),)
    ).fetchall()
    if len(rows) < 2 or any(b[1] > a[1] for a, b in itertools.pairwise(rows)):
        return None
    (start, first), (end, last) = rows[0], rows[-1]
    drop = round(first - last, 2)
    cost = _cost(db, "deepseek", datetime.fromisoformat(start), datetime.fromisoformat(end))
    drift = round((cost - drop) / drop * 100, 1) if drop > 0 else None
    return {"from": start, "to": end, "balance_drop_usd": drop, "computed_cost_usd": round(cost, 6), "drift_pct": drift}


def _balance(db: sqlite3.Connection, now: datetime) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT ts, total, is_available FROM balances WHERE currency = 'USD' ORDER BY ts DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return {
        "read_at": row[0],
        "total_usd": row[1],
        "is_available": bool(row[2]),
        **{name: balance_drop(db, now - span) for name, span in WINDOWS.items()},
    }


def provider_report(db: sqlite3.Connection, provider: str, now: datetime) -> dict[str, Any]:
    windows = WINDOWS | {"month_to_date": now - now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)}
    cost = {name: _cost(db, provider, now - span, now) for name, span in windows.items()}
    per_post = {}
    for name, span in windows.items():
        published = _published(db, now - span)
        per_post[name] = round(cost[name] / published, 6) if published else None
    (unpriced,) = db.execute(
        "SELECT COUNT(*) FROM ai_calls WHERE provider = ? AND cost_usd IS NULL", (provider,)
    ).fetchone()
    calls = dict(
        db.execute(
            "SELECT status, COUNT(*) FROM ai_calls WHERE provider = ? AND ts >= ? GROUP BY status",
            (provider, (now - WINDOWS["last_7d"]).isoformat()),
        ).fetchall()
    )
    report: dict[str, Any] = {
        "cost_usd": {name: round(value, 6) for name, value in cost.items()},
        "cost_per_published_post_usd": per_post,
        "wasted_usd": {
            name: round(_cost(db, provider, now - span, now, "AND (wasted = 1 OR status != 'ok')"), 6)
            for name, span in windows.items()
        },
        "spike": spike(db, provider, now),
        "calls_last_7d": calls,
        "unpriced_calls": unpriced,
        "rate_limits": _rate_limits(db, provider),
        "provider_usage_api": PROVIDER_USAGE_API.get(provider),
    }
    if provider == "deepseek":
        report["balance"] = _balance(db, now)
    return report


def build_report(cfg: Config, db: sqlite3.Connection, now: datetime) -> dict[str, Any]:
    configured = [provider_of(cfg.transcribe_base_url), provider_of(cfg.llm_base_url)]
    seen = [row[0] for row in db.execute("SELECT DISTINCT provider FROM ai_calls")]
    return {
        "generated_at": now.isoformat(),
        "currency": "USD",
        "providers": {p: provider_report(db, p, now) for p in dict.fromkeys(configured + seen)},
        "other_paid_engines": [],
        "pricing_sources": {"groq": GROQ_SOURCE, "deepseek": DEEPSEEK_SOURCE, "read_on": PRICES_READ_ON},
        "pricing_limits": PRICING_LIMITS,
    }
