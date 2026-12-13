import functools
import logging
import os
import sqlite3
import sys
import tempfile
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

from instagram_rss import ai, feed, media, rsshub, store
from instagram_rss.config import GLOBAL_FEED, Config, ConfigError, load

logger = logging.getLogger("instagram_rss")


def summarize_post(cfg: Config, client: httpx.Client, post: rsshub.Post) -> ai.Summary:
    transcript = ""
    if post.video_url:
        with tempfile.TemporaryDirectory() as tmp:
            audio = media.extract_audio(post.video_url, Path(tmp) / "audio.mp3")
            transcript = ai.transcribe(
                client,
                cfg.transcribe_base_url,
                cfg.transcribe_api_key,
                cfg.transcribe_model,
                audio,
            )
    return ai.summarize(
        client,
        cfg.llm_base_url,
        cfg.llm_api_key,
        cfg.llm_model,
        cfg.summary_language,
        post.caption,
        transcript,
    )


def process_account(cfg: Config, client: httpx.Client, db: sqlite3.Connection, account: str) -> None:
    posts = rsshub.fetch_posts(client, cfg.rsshub_url, account)
    settled = store.settled_ids(db, account)
    # shortcut: only the BACKFILL newest posts are ever considered; more posts than that between two polls are skipped.
    for post in [p for p in posts if p.media_type in cfg.media_types][: cfg.backfill]:
        if post.id in settled:
            continue
        try:
            summary = summarize_post(cfg, client, post)
        except Exception:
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
    for account in cfg.accounts:
        entries = store.latest_entries(db, (account,), cfg.feed_size)
        content = feed.render_rss(
            f"@{account} on Instagram",
            f"https://www.instagram.com/{account}/",
            f"Summaries of the latest posts of @{account}",
            entries,
        )
        feed.write_atomic(feeds_dir / f"{account}.xml", content)
    entries = store.latest_entries(db, cfg.accounts, cfg.feed_size)
    content = feed.render_rss(
        "Instagram summaries",
        "https://www.instagram.com/",
        f"Latest posts of {', '.join(cfg.accounts)}",
        entries,
    )
    feed.write_atomic(feeds_dir / f"{GLOBAL_FEED}.xml", content)


def run_cycle(cfg: Config, client: httpx.Client, db: sqlite3.Connection, feeds_dir: Path) -> None:
    for account in cfg.accounts:
        try:
            process_account(cfg, client, db, account)
        except Exception:
            logger.exception("account %s skipped this cycle", account)
    write_feeds(cfg, db, feeds_dir)


def serve(root: Path, port: int) -> ThreadingHTTPServer:
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(root))
    server = ThreadingHTTPServer(("0.0.0.0", port), handler)  # noqa: S104 - container service, reached through Docker or Tailscale
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = load(os.environ)
    except ConfigError as err:
        sys.exit(f"config error: {err}")
    www = cfg.data_dir / "www"
    feeds_dir = www / "feeds"
    feeds_dir.mkdir(parents=True, exist_ok=True)
    db = store.connect(cfg.data_dir / "posts.db")
    serve(www, cfg.port)
    logger.info("serving %s on :%d, accounts: %s", feeds_dir, cfg.port, ", ".join(cfg.accounts))
    with httpx.Client(timeout=120) as client:
        while True:
            run_cycle(cfg, client, db, feeds_dir)
            time.sleep(cfg.poll_interval)


if __name__ == "__main__":
    main()
