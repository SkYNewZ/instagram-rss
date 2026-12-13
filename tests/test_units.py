import json
import os
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree as ET

import httpx
import pytest
from shared import ENV, FIXTURE

from instagram_rss import ai, config, feed, rsshub, store


def make_post(id_: str = "1", day: int = 1, video: bool = True, account: str = "acc") -> rsshub.Post:
    return rsshub.Post(
        account=account,
        id=id_,
        url=f"https://www.instagram.com/p/{id_}/",
        published=datetime(2026, 12, day, tzinfo=UTC),
        caption="caption",
        video_url="https://cdn.example.test/v.mp4" if video else None,
    )


SUMMARY = ai.Summary(title="Titre", bullets=("Point <un>", 'L\'auteur dit "oui"'), tags=("ia", "dev"))


def test_config_defaults():
    cfg = config.load(ENV)
    assert cfg.accounts == ("laforet.dev",)
    assert cfg.media_types == {"video"}
    assert (cfg.poll_interval, cfg.backfill, cfg.feed_size, cfg.port) == (
        7200,
        5,
        20,
        8080,
    )
    assert cfg.llm_base_url == "https://api.deepseek.com"
    assert cfg.transcribe_model == "whisper-large-v3-turbo"
    assert cfg.summary_language == "fr"
    assert cfg.data_dir == Path("/data")


def test_config_parses_lists_and_strips_urls():
    cfg = config.load(
        ENV
        | {
            "ACCOUNTS": " A.b , c_d,a.b ",
            "MEDIA_TYPES": "video,IMAGE",
            "RSSHUB_URL": "http://x:1200/",
            "BACKFILL": "2",
        }
    )
    assert cfg.accounts == ("a.b", "c_d")
    assert cfg.media_types == {"video", "image"}
    assert cfg.rsshub_url == "http://x:1200"
    assert cfg.backfill == 2


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"ACCOUNTS": ""}, "ACCOUNTS"),
        ({"LLM_API_KEY": ""}, "LLM_API_KEY"),
        ({"ACCOUNTS": "../etc"}, "invalid"),
        ({"ACCOUNTS": "all"}, "invalid"),
        ({"MEDIA_TYPES": "audio"}, "MEDIA_TYPES"),
        ({"POLL_INTERVAL": "soon"}, "integer"),
        ({"FEED_SIZE": "0"}, ">= 1"),
    ],
)
def test_config_rejects(override, message):
    with pytest.raises(config.ConfigError, match=message):
        config.load(ENV | override)


def test_parse_items_from_recorded_rsshub_feed():
    posts = rsshub.parse_items("laforet.dev", FIXTURE)
    assert [p.media_type for p in posts] == ["video", "video", "image"]
    first = posts[0]
    assert first.id == "4050865524744416816"
    assert first.url == "https://www.instagram.com/p/Dg3kLt7RG4w/"
    assert first.video_url == "https://cdn.example.test/4050865524744416816.mp4"
    assert first.caption.startswith("[575] J")
    assert "GPT-6.3 Astra" in first.caption
    assert first.published == datetime(2026, 12, 13, 0, 14, 52, tzinfo=UTC)
    assert posts[2].video_url is None


def test_parse_items_sorts_newest_first_and_unescapes():
    items = [
        {"id": 1, "url": "u1", "date_published": "2026-01-01T00:00:00Z", "content_html": ""},
        {"id": 2, "url": "u2", "date_published": "2026-02-01T00:00:00Z",
         "content_html": '<video><source src="https://c/v.mp4?a=1&amp;b=2"></video>'},
    ]  # fmt: skip
    posts = rsshub.parse_items("acc", {"items": items})
    assert [p.id for p in posts] == ["2", "1"]
    assert posts[0].video_url == "https://c/v.mp4?a=1&b=2"
    assert posts[1].caption == ""


def test_parse_items_rejects_feed_without_items():
    with pytest.raises(ValueError, match="no items"):
        rsshub.parse_items("acc", {"error": "blocked"})


def test_parse_summary_normalizes():
    content = json.dumps(
        {
            "title": " T ",
            "bullets": [" a", "b", "c", "d", "e", "f"],
            "tags": ["IA", "ia", " ", "x", "y", "z", "w"],
        }
    )
    summary = ai.parse_summary(content)
    assert summary == ai.Summary("T", ("a", "b", "c", "d", "e"), ("ia", "x", "y", "z"))


def test_parse_summary_tags_are_optional():
    assert ai.parse_summary('{"title": "T", "bullets": ["a"]}').tags == ()


@pytest.mark.parametrize(
    "content",
    [
        "   ",
        "[]",
        '{"bullets": ["a"]}',
        '{"title": " ", "bullets": ["a"]}',
        '{"title": "T", "bullets": []}',
        '{"title": "T", "bullets": ["a", " "]}',
        '{"title": "T", "bullets": "a"}',
        '{"title": "T", "bullets": ["a"], "tags": "x"}',
        '{"title": "T", "bullets": ["a"], "tags": [1]}',
    ],
)
def test_parse_summary_rejects(content):
    with pytest.raises(ai.SummaryError):
        ai.parse_summary(content)


def test_user_message_marks_missing_parts():
    assert ai.build_user_message("", "") == "Post caption:\n(none)\n\nVideo transcript:\n(no speech)"
    assert ai.build_user_message(" cap ", " said ") == "Post caption:\ncap\n\nVideo transcript:\nsaid"


def test_store_done_failure_and_latest(tmp_path):
    db = store.connect(tmp_path / "p.db")
    old, new, other = (
        make_post("1", 1),
        make_post("2", 2),
        make_post("3", 3, account="other"),
    )
    store.save_done(db, old, SUMMARY)
    store.save_done(db, new, SUMMARY)
    store.save_done(db, other, SUMMARY)
    entries = store.latest_entries(db, ("acc",), 10)
    assert [e.id for e in entries] == ["2", "1"]
    assert entries[0].summary == SUMMARY
    assert entries[0].published == new.published
    assert [e.id for e in store.latest_entries(db, ("acc", "other"), 2)] == ["3", "2"]

    failing = make_post("4", 4)
    assert store.record_failure(db, failing) == 1
    assert store.settled_ids(db, "acc") == {"1", "2"}
    assert store.record_failure(db, failing) == 2
    assert store.record_failure(db, failing) == 3
    assert store.settled_ids(db, "acc") == {"1", "2", "4"}
    assert [e.id for e in store.latest_entries(db, ("acc",), 10)] == ["2", "1"]


def test_store_retry_success_after_failure(tmp_path):
    db = store.connect(tmp_path / "p.db")
    post = make_post("1")
    store.record_failure(db, post)
    store.save_done(db, post, SUMMARY)
    assert store.settled_ids(db, "acc") == {"1"}
    assert len(store.latest_entries(db, ("acc",), 10)) == 1


def test_render_rss():
    entry = store.Entry(
        "acc",
        "42",
        "https://www.instagram.com/p/x/",
        datetime(2026, 12, 13, 8, tzinfo=UTC),
        SUMMARY,
    )
    root = ET.fromstring(feed.render_rss("T", "https://l/", "D", [entry]))
    assert root.tag == "rss"
    assert root.get("version") == "2.0"
    channel = root.find("channel")
    assert channel is not None
    assert [channel.findtext(k) for k in ("title", "link", "description")] == [
        "T",
        "https://l/",
        "D",
    ]
    item = channel.find("item")
    assert item is not None
    assert item.findtext("title") == "Titre"
    assert item.findtext("link") == "https://www.instagram.com/p/x/"
    guid = item.find("guid")
    assert guid is not None
    assert guid.text == "instagram:42"
    assert guid.get("isPermaLink") == "false"
    assert item.findtext("pubDate") == "Sun, 13 Dec 2026 08:00:00 +0000"
    assert item.findtext(f"{{{feed.DC}}}creator") == "acc"
    assert [c.text for c in item.findall("category")] == ["ia", "dev"]
    assert item.findtext("description") == (
        '<ul><li>Point &lt;un&gt;</li><li>L\'auteur dit "oui"</li></ul>'
        '<p><a href="https://www.instagram.com/p/x/">@acc on Instagram</a></p>'
    )


def test_write_atomic_replaces(tmp_path):
    path = tmp_path / "f.xml"
    feed.write_atomic(path, b"one")
    feed.write_atomic(path, b"two")
    assert path.read_bytes() == b"two"
    assert [p.name for p in tmp_path.iterdir()] == ["f.xml"]


def test_parse_items_normalizes_offsets_to_utc():
    items = [
        {"id": 1, "url": "u1", "date_published": "2026-12-13T00:30:00+01:00", "content_html": ""},
        {"id": 2, "url": "u2", "date_published": "2026-12-12T23:45:00Z", "content_html": ""},
    ]
    posts = rsshub.parse_items("acc", {"items": items})
    assert [p.id for p in posts] == ["2", "1"]
    assert posts[1].published.isoformat() == "2026-12-12T23:30:00+00:00"


def test_write_atomic_keeps_unchanged_file(tmp_path):
    path = tmp_path / "f.xml"
    feed.write_atomic(path, b"same")
    os.utime(path, (0, 0))
    feed.write_atomic(path, b"same")
    assert path.stat().st_mtime == 0


def test_summarize_rejects_truncated_reply():
    reply = {"choices": [{"finish_reason": "length", "message": {"content": '{"title": "T", "bul'}}]}
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=reply)))
    with pytest.raises(ai.SummaryError, match="max_tokens"):
        ai.summarize(client, config.load(ENV), "caption", "transcript", lambda _: None)
