import os
import sys
import time
import urllib.request
from collections.abc import Mapping
from pathlib import Path

from instagram_rss.main import HEARTBEAT


def heartbeat_is_fresh(env: Mapping[str, str], now: float) -> bool:
    path = Path(env.get("DATA_DIR") or "/data") / HEARTBEAT
    max_age = 2 * int(env.get("POLL_INTERVAL") or 7200) + 600
    return path.exists() and now - path.stat().st_mtime < max_age


def main() -> None:
    urllib.request.urlopen(f"http://127.0.0.1:{os.environ.get('PORT') or 8080}/", timeout=4)
    if not heartbeat_is_fresh(os.environ, time.time()):
        sys.exit("no account listed for two poll intervals: check RSSHub and INSTAGRAM_COOKIE")


if __name__ == "__main__":
    main()
