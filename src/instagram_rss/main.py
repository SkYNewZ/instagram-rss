import functools
import json
import logging
import os
import signal
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

from instagram_rss import ai, feed, media, rsshub, store, usage
from instagram_rss.config import GLOBAL_FEED, Config, ConfigError, load

logger = logging.getLogger("instagram_rss")
HEARTBEAT = "last_ok"
USAGE_REPORT = "usage.json"


def summarize_post(cfg: Config, client: httpx.Client, post: rsshub.Post, record: ai.Record) -> ai.Summary:
    transcript = ""
    if post.video_url:
        with tempfile.TemporaryDirectory() as tmp:
            audio = media.extract_audio(post.video_url, Path(tmp) / "audio.mp3")
            transcript = ai.transcribe(client, cfg, audio, record)
    return ai.summarize(client, cfg, post.caption, transcript, record)


POST_SPECIFIC_STATUS = frozenset({413, 415, 422})


def is_post_failure(exc: Exception) -> bool:
    # Outages, rate limits and bad keys are not the post's fault: retry them every cycle without spending an attempt.
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in POST_SPECIFIC_STATUS
    return not isinstance(exc, httpx.TransportError)


def process_account(cfg: Config, client: httpx.Client, db: sqlite3.Connection, account: str) -> None:
    posts = rsshub.fetch_posts(client, cfg.rsshub_url, account)
    settled = store.settled_ids(db, account)
    # shortcut: only the BACKFILL newest posts are ever considered; more posts than that between two polls are skipped.
    for post in [p for p in posts if p.media_type in cfg.media_types][: cfg.backfill]:
        if post.id in settled:
            continue
        started = datetime.now(UTC)
        try:
            summary = summarize_post(cfg, client, post, usage.recorder(db, account, post.id))
        except Exception as exc:
            # Every call of a failed attempt is redone next time: its cost is waste.
            store.mark_wasted(db, account, post.id, started)
            if not is_post_failure(exc):
                logger.exception("post %s/%s skipped this cycle, provider unavailable", account, post.id)
                continue
            attempts = store.record_failure(db, post)
            logger.exception(
                "post %s/%s failed (attempt %d/%d)",
                account,
                post.id,
                attempts,
                store.MAX_ATTEMPTS,
            )
            continue
        store.save_done(db, post, summary)
        logger.info("post %s/%s summarized: %s", account, post.id, summary.title)


def write_feeds(cfg: Config, db: sqlite3.Connection, feeds_dir: Path) -> None:
    feeds: list[tuple[str, tuple[str, ...], str, str, str]] = [
        (account, (account,), f"@{account} on Instagram", f"https://www.instagram.com/{account}/",
         f"Summaries of the latest posts of @{account}")
        for account in cfg.accounts
    ]  # fmt: skip
    feeds.append((GLOBAL_FEED, cfg.accounts, "Instagram summaries", "https://www.instagram.com/",
                  f"Latest posts of {', '.join(cfg.accounts)}"))  # fmt: skip
    for name, accounts, title, link, description in feeds:
        entries = store.latest_entries(db, accounts, cfg.feed_size)
        feed.write_atomic(feeds_dir / f"{name}.xml", feed.render_rss(title, link, description, entries))


def run_cycle(cfg: Config, client: httpx.Client, db: sqlite3.Connection, feeds_dir: Path) -> None:
    for account in cfg.accounts:
        try:
            process_account(cfg, client, db, account)
        except Exception:
            logger.exception("account %s skipped this cycle", account)
        else:
            # The Docker healthcheck fails when no account could be listed for two cycles (e.g. Instagram blocks the IP).
            (cfg.data_dir / HEARTBEAT).touch()
    write_feeds(cfg, db, feeds_dir)
    usage.poll_balance(cfg, client, db)
    try:
        report = usage.build_report(cfg, db, datetime.now(UTC))
        feed.write_atomic(feeds_dir.parent / USAGE_REPORT, json.dumps(report, indent=2).encode())
    except Exception:
        logger.exception("usage report not written this cycle")


def serve(root: Path, port: int) -> ThreadingHTTPServer:
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(root))
    server = ThreadingHTTPServer(("0.0.0.0", port), handler)  # noqa: S104 - container service, reached through Docker or Tailscale
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # PID 1 in a container ignores SIGTERM unless a handler is set: without it every stop ends in SIGKILL.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        cfg = load(os.environ)
    except ConfigError as err:
        sys.exit(f"config error: {err}")
    www = cfg.data_dir / "www"
    feeds_dir = www / "feeds"
    feeds_dir.mkdir(parents=True, exist_ok=True)
    db = store.connect(cfg.data_dir / "posts.db")
    (cfg.data_dir / HEARTBEAT).touch()
    serve(www, cfg.port)
    logger.info("serving %s on :%d, accounts: %s", feeds_dir, cfg.port, ", ".join(cfg.accounts))
    with httpx.Client(timeout=120) as client:
        while True:
            run_cycle(cfg, client, db, feeds_dir)
            time.sleep(cfg.poll_interval)


if __name__ == "__main__":
    main()
