import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from shared import BALANCE, DEEPSEEK_CHAT, GROQ_SECONDS, GROQ_TRANSCRIPTION, FakeApis, run

from instagram_rss import ai, config, media, rsshub, store, usage

ENV = {"ACCOUNTS": "laforet.dev", "TRANSCRIBE_API_KEY": "stt-key", "LLM_API_KEY": "llm-key"}
PEAK = datetime(2026, 12, 14, 7, tzinfo=UTC)
OFF_PEAK = datetime(2026, 12, 13, 7, tzinfo=UTC)
GROQ_URL = "https://api.groq.com/openai/v1"
DEEPSEEK_URL = "https://api.deepseek.com"
USAGE = DEEPSEEK_CHAT["body"]["usage"]
# 270 cache-miss input tokens and 331 output tokens from the recorded reply, at peak deepseek-v4-pro prices.
V4_PRO_PEAK = (270 * 1.32 + 331 * 3.96) / 1e6
FLASH_PEAK = (270 * 0.3 + 331 * 1.2) / 1e6
GROQ_COST = GROQ_SECONDS / 3600 * 0.04


def call(base_url: str, model: str, units: dict, status: str = "ok") -> ai.Call:
    return ai.Call("x", base_url, model, status, units)


def test_recorded_reply_reasoning_is_inside_completion():
    assert USAGE["completion_tokens_details"]["reasoning_tokens"] <= USAGE["completion_tokens"]
    assert USAGE["prompt_tokens"] == USAGE["prompt_cache_hit_tokens"] + USAGE["prompt_cache_miss_tokens"]


@pytest.mark.parametrize(
    ("ts", "peak"),
    [
        (datetime(2026, 12, 14, 0, 59, tzinfo=UTC), False),
        (datetime(2026, 12, 14, 1, tzinfo=UTC), True),
        (datetime(2026, 12, 14, 3, 59, tzinfo=UTC), True),
        (datetime(2026, 12, 14, 4, tzinfo=UTC), False),
        (datetime(2026, 12, 14, 5, 59, tzinfo=UTC), False),
        (datetime(2026, 12, 14, 6, tzinfo=UTC), True),
        (datetime(2026, 12, 18, 9, 59, tzinfo=UTC), True),
        (datetime(2026, 12, 18, 10, tzinfo=UTC), False),
        (datetime(2026, 12, 19, 7, tzinfo=UTC), False),
        (datetime(2026, 12, 14, 8, 30, tzinfo=UTC).astimezone(), True),
    ],
)
def test_deepseek_peak_hours(ts, peak):
    assert usage.is_peak(ts) is peak


def test_deepseek_price_from_recorded_usage():
    assert usage.price("deepseek", call(DEEPSEEK_URL, "deepseek-v4-pro", USAGE), PEAK) == pytest.approx(V4_PRO_PEAK)
    assert usage.price("deepseek", call(DEEPSEEK_URL, "deepseek-v4-pro", USAGE), OFF_PEAK) == pytest.approx(
        V4_PRO_PEAK / 2
    )
    hits = USAGE | {"prompt_cache_hit_tokens": 1_000_000, "prompt_cache_miss_tokens": 0, "completion_tokens": 0}
    assert usage.price("deepseek", call(DEEPSEEK_URL, "deepseek-flash", hits), PEAK) == pytest.approx(0.006)
    assert usage.price("deepseek", call(DEEPSEEK_URL, "deepseek-v4-flash", USAGE), PEAK) == pytest.approx(FLASH_PEAK)


def test_groq_price_bills_duration_with_a_minimum():
    turbo = usage.price("groq", call(GROQ_URL, "whisper-large-v3-turbo", {"audio_seconds": 3600}), PEAK)
    assert turbo == pytest.approx(0.04)
    full = usage.price("groq", call(GROQ_URL, "whisper-large-v3", {"audio_seconds": 1800}), PEAK)
    assert full == pytest.approx(0.0555)
    short = usage.price("groq", call(GROQ_URL, "whisper-large-v3-turbo", {"audio_seconds": 2.5}), PEAK)
    assert short == pytest.approx(10 / 3600 * 0.04)


def test_unknown_model_or_host_is_not_priced():
    assert usage.price("deepseek", call(DEEPSEEK_URL, "deepseek-v9", USAGE), PEAK) is None
    assert usage.price("groq", call(GROQ_URL, "distil-whisper", {"audio_seconds": 60}), PEAK) is None
    assert usage.price("api.mistral.ai", call("https://api.mistral.ai/v1", "voxtral", {}), PEAK) is None


@pytest.mark.parametrize("status", ["429_retried", "error"])
def test_rejected_calls_cost_nothing(status):
    assert usage.price("groq", call(GROQ_URL, "whisper-large-v3-turbo", {}, status), PEAK) == 0.0


def test_truncated_summary_is_billed():
    truncated = call(DEEPSEEK_URL, "deepseek-v4-pro", USAGE, "summary_error")
    assert usage.price("deepseek", truncated, PEAK) == pytest.approx(V4_PRO_PEAK)


def test_provider_of():
    assert usage.provider_of(GROQ_URL) == "groq"
    assert usage.provider_of(DEEPSEEK_URL) == "deepseek"
    assert usage.provider_of("https://api.mistral.ai/v1") == "api.mistral.ai"


def test_rate_limit_retries_and_errors_are_recorded(monkeypatch):
    monkeypatch.setattr(ai.time, "sleep", lambda _: None)
    calls: list[ai.Call] = []
    limited = httpx.Response(429, headers={"x-ratelimit-remaining-requests": "0", "server": "x"})
    replies = iter([limited, limited, limited, limited])
    client = httpx.Client(transport=httpx.MockTransport(lambda _: next(replies)))
    with pytest.raises(httpx.HTTPStatusError):
        ai.summarize(client, config.load(ENV), "caption", "transcript", calls.append)
    assert [c.status for c in calls] == ["429_retried"] * 3 + ["error"]
    assert calls[0].rate_limits == {"x-ratelimit-remaining-requests": "0"}
    assert calls[-1].units == {"http_status": 429}


def test_truncated_summary_records_its_usage():
    reply = {"choices": [{"finish_reason": "length", "message": {"content": "{"}}], "usage": USAGE}
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=reply)))
    calls: list[ai.Call] = []
    with pytest.raises(ai.SummaryError):
        ai.summarize(client, config.load(ENV), "caption", "transcript", calls.append)
    assert [(c.engine, c.status, c.units) for c in calls] == [("summary", "summary_error", USAGE)]


def test_transcription_records_duration_and_rate_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "audio_seconds", lambda _: GROQ_SECONDS)
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"mp3")
    reply = httpx.Response(200, headers=GROQ_TRANSCRIPTION["headers"], json=GROQ_TRANSCRIPTION["body"])
    client = httpx.Client(transport=httpx.MockTransport(lambda _: reply))
    calls: list[ai.Call] = []
    text = ai.transcribe(client, config.load(ENV), audio, calls.append)
    assert text.startswith("Bonjour à tous")
    assert calls == [
        ai.Call("transcription", GROQ_URL, "whisper-large-v3-turbo", "ok", {"audio_seconds": GROQ_SECONDS},
                GROQ_TRANSCRIPTION["headers"])
    ]  # fmt: skip


@pytest.mark.skipif(shutil.which("ffprobe") is None, reason="needs ffprobe")
def test_audio_seconds_with_ffprobe(tmp_path):
    audio = tmp_path / "a.mp3"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=2", str(audio)], check=True)
    assert media.audio_seconds(audio) == pytest.approx(2, abs=0.1)
    with pytest.raises(media.MediaError, match="ffprobe failed"):
        media.audio_seconds(tmp_path / "missing.mp3")


def report(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "www" / "usage.json").read_text())


def costs(tmp_path: Path) -> list[tuple[str, str, float, int]]:
    db = store.connect(tmp_path / "posts.db")
    return db.execute("SELECT provider, ts, cost_usd, wasted FROM ai_calls ORDER BY provider, ts").fetchall()


def expected_flash(ts: str) -> float:
    return FLASH_PEAK if usage.is_peak(datetime.fromisoformat(ts)) else FLASH_PEAK / 2


@pytest.mark.usefixtures("fake_audio")
def test_cycle_writes_usage_report_from_recorded_replies(tmp_path):
    run(tmp_path, FakeApis())
    rows = costs(tmp_path)
    assert [(p, c) for p, _, c, _ in rows if p == "groq"] == [("groq", pytest.approx(GROQ_COST))] * 2
    deepseek = sum(expected_flash(ts) for p, ts, _, _ in rows if p == "deepseek")
    data = report(tmp_path)
    assert set(data["providers"]) == {"groq", "deepseek"}
    groq, ds = data["providers"]["groq"], data["providers"]["deepseek"]
    assert groq["cost_usd"]["last_24h"] == pytest.approx(2 * GROQ_COST, abs=1e-6)
    assert groq["cost_usd"]["month_to_date"] == pytest.approx(2 * GROQ_COST, abs=1e-6)
    assert ds["cost_usd"]["last_7d"] == pytest.approx(deepseek, abs=1e-6)
    assert groq["cost_per_published_post_usd"]["last_24h"] == pytest.approx(GROQ_COST, abs=1e-6)
    assert ds["wasted_usd"]["last_24h"] == 0
    assert groq["spike"] is None
    assert groq["calls_last_7d"] == {"ok": 2}
    assert groq["rate_limits"]["headers"] == GROQ_TRANSCRIPTION["headers"]
    assert ds["rate_limits"] is None
    assert groq["provider_usage_api"] is None
    assert ds["provider_usage_api"] == "GET /user/balance"
    assert ds["balance"]["total_usd"] == float(BALANCE["balance_infos"][0]["total_balance"])
    assert ds["balance"]["is_available"] is True
    assert data["other_paid_engines"] == []


@pytest.mark.usefixtures("fake_audio")
def test_failed_attempts_count_as_waste(tmp_path):
    run(tmp_path, FakeApis(fail_ids=frozenset({"[575]"})))
    groq = report(tmp_path)["providers"]["groq"]
    assert groq["wasted_usd"]["last_24h"] == pytest.approx(GROQ_COST, abs=1e-6)
    assert groq["cost_usd"]["last_24h"] == pytest.approx(2 * GROQ_COST, abs=1e-6)
    assert report(tmp_path)["providers"]["deepseek"]["calls_last_7d"] == {"ok": 1, "error": 1}


@pytest.mark.usefixtures("fake_audio")
def test_balance_failure_does_not_block_the_cycle(tmp_path):
    out = run(tmp_path, FakeApis(balance_status=503))
    assert (out / "laforet.dev.xml").exists()
    assert report(tmp_path)["providers"]["deepseek"]["balance"] is None


@pytest.mark.usefixtures("fake_audio")
def test_balance_is_not_polled_for_other_providers(tmp_path):
    apis = FakeApis()
    run(tmp_path, apis, LLM_BASE_URL="https://api.mistral.ai/v1", LLM_MODEL="mistral-small")
    assert not [r for r in apis.requests if r.url.path.endswith("/user/balance")]
    assert report(tmp_path)["providers"]["api.mistral.ai"]["unpriced_calls"] == 2


@pytest.mark.usefixtures("fake_audio")
def test_report_never_contains_keys(tmp_path):
    run(tmp_path, FakeApis())
    text = (tmp_path / "www" / "usage.json").read_text()
    assert "stt-key" not in text
    assert "llm-key" not in text
    assert "Bearer" not in text


def seed(db, provider: str, ts: datetime, cost: float) -> None:
    store.save_call(db, ts, provider, "a", "p", ai.Call("summary", "u", "m", "ok"), cost)


@pytest.mark.parametrize(
    ("daily", "today", "expected"),
    [
        ([1, 1, 1, 1, 1, 1, 1], 2.5, True),
        ([1, 1, 1, 1, 1, 1, 1], 2.0, False),
        ([0, 0, 0, 0, 3, 3, 3], 0.1, True),
        ([5, 5, 5, 1, 1, 1, 1], 2.5, True),
    ],
)
def test_spike_compares_last_day_to_median_of_previous_week(tmp_path, daily, today, expected):
    db = store.connect(tmp_path / "posts.db")
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    for k, cost in enumerate(daily, start=1):
        seed(db, "deepseek", now - timedelta(days=k, hours=1), cost)
    seed(db, "deepseek", now - timedelta(days=8, hours=1), 100)
    seed(db, "deepseek", now - timedelta(hours=1), today)
    assert usage.spike(db, "deepseek", now) is expected


def test_spike_needs_eight_days_of_history(tmp_path):
    db = store.connect(tmp_path / "posts.db")
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    assert usage.spike(db, "deepseek", now) is None
    seed(db, "deepseek", now - timedelta(days=7, hours=23), 1)
    seed(db, "deepseek", now - timedelta(hours=1), 9)
    assert usage.spike(db, "deepseek", now) is None
    seed(db, "deepseek", now - timedelta(days=8), 1)
    assert usage.spike(db, "deepseek", now) is True


def balance(total: str) -> dict:
    return BALANCE | {"balance_infos": [BALANCE["balance_infos"][0] | {"total_balance": total}]}


def test_balance_drop_compares_to_cost_between_readings(tmp_path):
    db = store.connect(tmp_path / "posts.db")
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    store.save_balance(db, now - timedelta(hours=20), balance("10.00"))
    seed(db, "deepseek", now - timedelta(hours=21), 5)
    seed(db, "deepseek", now - timedelta(hours=10), 0.98)
    seed(db, "groq", now - timedelta(hours=10), 7)
    store.save_balance(db, now - timedelta(hours=2), balance("9.00"))
    seed(db, "deepseek", now - timedelta(hours=1), 3)
    assert usage.balance_drop(db, now - timedelta(days=1)) == {
        "from": (now - timedelta(hours=20)).isoformat(),
        "to": (now - timedelta(hours=2)).isoformat(),
        "balance_drop_usd": 1.0,
        "computed_cost_usd": 0.98,
        "drift_pct": -2.0,
    }


def test_balance_drop_is_unknown_across_a_top_up_or_without_spend(tmp_path):
    db = store.connect(tmp_path / "posts.db")
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    store.save_balance(db, now - timedelta(hours=3), balance("10.00"))
    assert usage.balance_drop(db, now - timedelta(days=1)) is None
    store.save_balance(db, now - timedelta(hours=2), balance("10.00"))
    flat = usage.balance_drop(db, now - timedelta(days=1))
    assert flat is not None
    assert flat["drift_pct"] is None
    store.save_balance(db, now - timedelta(hours=1), balance("20.00"))
    assert usage.balance_drop(db, now - timedelta(days=1)) is None


def test_report_windows_and_waste(tmp_path):
    db = store.connect(tmp_path / "posts.db")
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    seed(db, "deepseek", now - timedelta(hours=2), 1)
    seed(db, "deepseek", now - timedelta(days=3), 2)
    seed(db, "deepseek", now - timedelta(days=12), 4)
    seed(db, "deepseek", now - timedelta(days=25), 8)
    store.save_call(
        db, now - timedelta(hours=1), "deepseek", "a", "p", ai.Call("summary", "u", "m", "summary_error"), 16
    )
    store.save_done(db, rsshub.Post("a", "p", "u", now, "c", None), ai.Summary("t", ("b",), ()))
    report = usage.provider_report(db, "deepseek", now)
    assert report["cost_usd"] == {"last_24h": 17, "last_7d": 19, "month_to_date": 23}
    assert report["wasted_usd"] == {"last_24h": 16, "last_7d": 16, "month_to_date": 16}
    assert report["calls_last_7d"] == {"ok": 2, "summary_error": 1}
    assert report["unpriced_calls"] == 0
    assert "balance" in report
    assert "balance" not in usage.provider_report(db, "groq", now)


def test_missing_units_are_not_priced():
    assert usage.price("deepseek", call(DEEPSEEK_URL, "deepseek-v4-pro", {}), PEAK) is None
    assert usage.price("groq", call(GROQ_URL, "whisper-large-v3-turbo", {}), PEAK) is None


def test_recording_failure_never_fails_the_call(tmp_path):
    db = store.connect(tmp_path / "posts.db")
    db.execute("DROP TABLE ai_calls")
    usage.recorder(db, "a", "p")(call(DEEPSEEK_URL, "deepseek-v4-pro", USAGE))


def test_non_json_summary_reply_is_recorded():
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text="<html>")))
    calls: list[ai.Call] = []
    with pytest.raises(json.JSONDecodeError):
        ai.summarize(client, config.load(ENV), "caption", "transcript", calls.append)
    assert [(c.status, c.units) for c in calls] == [("summary_error", {})]


class BalanceTimeout(FakeApis):
    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user/balance":
            raise httpx.ReadTimeout("balance", request=request)
        return super().__call__(request)


@pytest.mark.usefixtures("fake_audio")
def test_balance_timeout_does_not_block_the_cycle(tmp_path):
    out = run(tmp_path, BalanceTimeout())
    assert (out / "laforet.dev.xml").exists()
    assert report(tmp_path)["providers"]["deepseek"]["balance"] is None
