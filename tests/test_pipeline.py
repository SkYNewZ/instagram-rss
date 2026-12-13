import json
import shutil
import subprocess
from pathlib import Path
from xml.etree import ElementTree as ET

import httpx
import pytest
from shared import FIXTURE

from instagram_rss import ai, config, health, main, media, store

ENV = {
    "ACCOUNTS": "laforet.dev",
    "TRANSCRIBE_API_KEY": "stt-key",
    "LLM_API_KEY": "llm-key",
    "RSSHUB_URL": "http://rsshub:1200",
}
SUMMARY = {"title": "Sujet", "bullets": ["Il dit ceci."], "tags": ["ia"]}


class FakeApis:
    def __init__(
        self,
        fail_ids: frozenset[str] = frozenset(),
        broken_accounts: frozenset[str] = frozenset(),
        fail_status: int = 422,
    ):
        self.fail_ids = fail_ids
        self.fail_status = fail_status
        self.broken_accounts = broken_accounts
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "rsshub":
            broken = request.url.path.rsplit("/", 1)[-1] in self.broken_accounts
            return httpx.Response(503 if broken else 200, json=FIXTURE)
        if request.url.path.endswith("/audio/transcriptions"):
            return httpx.Response(200, json={"text": " bonjour "})
        body = json.loads(request.content)
        if any(i in body["messages"][1]["content"] for i in self.fail_ids):
            return httpx.Response(self.fail_status)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(SUMMARY)}}]})


@pytest.fixture
def fake_audio(monkeypatch):
    def extract(url: str, out: Path) -> Path:
        out.write_bytes(b"mp3")
        return out

    monkeypatch.setattr(media, "extract_audio", extract)


def run(tmp_path: Path, apis: FakeApis, **env: str) -> Path:
    cfg = config.load(ENV | {"DATA_DIR": str(tmp_path)} | env)
    db = store.connect(tmp_path / "posts.db")
    with httpx.Client(transport=httpx.MockTransport(apis)) as client:
        main.run_cycle(cfg, client, db, tmp_path)
    return tmp_path


def items(path: Path) -> list[ET.Element]:
    return ET.parse(path).getroot().findall("channel/item")


@pytest.mark.usefixtures("fake_audio")
def test_cycle_summarizes_videos_and_writes_feeds(tmp_path):
    apis = FakeApis()
    out = run(tmp_path, apis)
    account_items = items(out / "laforet.dev.xml")
    assert [i.findtext("link") for i in account_items] == [
        "https://www.instagram.com/p/Dg3kLt7RG4w/",
        "https://www.instagram.com/p/Dg0tKZSo8Pa/",
    ]
    assert account_items[0].findtext("title") == "Sujet"
    assert len(items(out / "all.xml")) == 2

    listing = apis.requests[0]
    assert listing.url.path == "/instagram/user/laforet.dev"
    assert listing.url.params["format"] == "json"
    stt = [r for r in apis.requests if r.url.path == "/openai/v1/audio/transcriptions"]
    assert len(stt) == 2
    assert stt[0].headers["authorization"] == "Bearer stt-key"
    assert b"whisper-large-v3-turbo" in stt[0].content
    assert b'filename="audio.mp3"' in stt[0].content
    assert b"\r\n\r\nmp3\r\n" in stt[0].content
    chat = [r for r in apis.requests if r.url.path == "/chat/completions"]
    assert chat[0].headers["authorization"] == "Bearer llm-key"
    body = json.loads(chat[0].content)
    assert body["model"] == "deepseek-flash"
    assert body["response_format"] == {"type": "json_object"}
    assert body["max_tokens"] == ai.MAX_TOKENS
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert '"fr"' in body["messages"][0]["content"]
    assert "bonjour" in body["messages"][1]["content"]

    apis.requests.clear()
    run(tmp_path, apis)
    assert [r.url.host for r in apis.requests] == ["rsshub"]


@pytest.mark.usefixtures("fake_audio")
def test_images_are_summarized_from_caption_when_enabled(tmp_path):
    apis = FakeApis()
    out = run(tmp_path, apis, MEDIA_TYPES="image")
    assert len(items(out / "laforet.dev.xml")) == 1
    assert not [r for r in apis.requests if "transcriptions" in r.url.path]


@pytest.mark.usefixtures("fake_audio")
def test_backfill_limits_posts(tmp_path):
    out = run(tmp_path, FakeApis(), BACKFILL="1", MEDIA_TYPES="video,image")
    assert [i.findtext("link") for i in items(out / "laforet.dev.xml")] == ["https://www.instagram.com/p/Dg3kLt7RG4w/"]


@pytest.mark.usefixtures("fake_audio")
def test_failed_post_is_retried_then_given_up(tmp_path):
    apis = FakeApis(fail_ids=frozenset({"[575]"}))
    for _ in range(3):
        out = run(tmp_path, apis)
        assert [i.findtext("link") for i in items(out / "laforet.dev.xml")] == [
            "https://www.instagram.com/p/Dg0tKZSo8Pa/"
        ]
    apis.requests.clear()
    run(tmp_path, apis)
    assert [r.url.host for r in apis.requests] == ["rsshub"]


@pytest.mark.usefixtures("fake_audio")
def test_rsshub_failure_keeps_other_accounts_and_feeds(tmp_path):
    out = run(tmp_path, FakeApis(broken_accounts=frozenset({"broken"})), ACCOUNTS="broken,laforet.dev")
    assert items(out / "broken.xml") == []
    assert len(items(out / "laforet.dev.xml")) == 2
    assert len(items(out / "all.xml")) == 2


def test_feeds_are_served_over_http(tmp_path):
    (tmp_path / "feeds").mkdir()
    (tmp_path / "feeds" / "a.xml").write_bytes(b"<rss/>")
    server = main.serve(tmp_path, 0)
    try:
        response = httpx.get(f"http://127.0.0.1:{server.server_address[1]}/feeds/a.xml")
    finally:
        server.shutdown()
    assert response.status_code == 200
    assert response.content == b"<rss/>"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_extract_audio_with_ffmpeg(tmp_path):
    video = tmp_path / "in.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=1", "-f", "lavfi", "-i", "color=s=16x16:d=1",
         "-shortest", str(video)],
        check=True,
    )  # fmt: skip
    out = media.extract_audio(str(video), tmp_path / "a.mp3")
    assert out.stat().st_size > 0
    with pytest.raises(media.MediaError, match="ffmpeg failed"):
        media.extract_audio(str(tmp_path / "missing.mp4"), tmp_path / "b.mp3")


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_extract_audio_rejects_oversized(tmp_path, monkeypatch):
    video = tmp_path / "in.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            str(video),
        ],
        check=True,
    )
    monkeypatch.setattr(media, "MAX_AUDIO_BYTES", 10)
    with pytest.raises(media.MediaError, match="upload limit"):
        media.extract_audio(str(video), tmp_path / "a.mp3")


def test_rate_limited_request_is_retried(monkeypatch):
    monkeypatch.setattr(ai.time, "sleep", lambda _: None)
    replies = iter([httpx.Response(429, headers={"retry-after": "1"}), httpx.Response(429), httpx.Response(200)])
    with httpx.Client(transport=httpx.MockTransport(lambda _: next(replies))) as client:
        assert ai.post_with_retry(client, "https://api.test/x").status_code == 200


def test_rate_limit_gives_up_after_retries(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(ai.time, "sleep", sleeps.append)
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(429)))
    with pytest.raises(httpx.HTTPStatusError):
        ai.post_with_retry(client, "https://api.test/x")
    assert sleeps == [1.0, 2.0, 4.0]


@pytest.mark.usefixtures("fake_audio")
def test_provider_outage_spends_no_attempt(tmp_path):
    outage = FakeApis(fail_ids=frozenset({"[575]"}), fail_status=503)
    for _ in range(4):
        run(tmp_path, outage)
    out = run(tmp_path, FakeApis())
    assert len(items(out / "laforet.dev.xml")) == 2


@pytest.mark.parametrize(
    ("exc", "post_failure"),
    [
        (media.MediaError("no audio"), True),
        (httpx.HTTPStatusError("", request=httpx.Request("POST", "u"), response=httpx.Response(422)), True),
        (httpx.HTTPStatusError("", request=httpx.Request("POST", "u"), response=httpx.Response(503)), False),
        (httpx.HTTPStatusError("", request=httpx.Request("POST", "u"), response=httpx.Response(401)), False),
        (httpx.HTTPStatusError("", request=httpx.Request("POST", "u"), response=httpx.Response(400)), False),
        (httpx.ConnectTimeout("t"), False),
    ],
)
def test_is_post_failure(exc, post_failure):
    assert main.is_post_failure(exc) is post_failure


@pytest.mark.usefixtures("fake_audio")
def test_heartbeat_only_on_successful_listing(tmp_path):
    run(tmp_path, FakeApis(broken_accounts=frozenset({"laforet.dev"})))
    assert not (tmp_path / main.HEARTBEAT).exists()
    run(tmp_path, FakeApis())
    assert (tmp_path / main.HEARTBEAT).exists()


def test_heartbeat_freshness(tmp_path):
    env = {"DATA_DIR": str(tmp_path), "POLL_INTERVAL": "100"}
    assert not health.heartbeat_is_fresh(env, 0)
    (tmp_path / main.HEARTBEAT).touch()
    mtime = (tmp_path / main.HEARTBEAT).stat().st_mtime
    assert health.heartbeat_is_fresh(env, mtime + 799)
    assert not health.heartbeat_is_fresh(env, mtime + 800)
