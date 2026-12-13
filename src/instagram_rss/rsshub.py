import html
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

VIDEO_SRC_RE = re.compile(r'<source src="([^"]+)"')


@dataclass(frozen=True)
class Post:
    account: str
    id: str
    url: str
    published: datetime
    caption: str
    video_url: str | None

    @property
    def media_type(self) -> str:
        return "video" if self.video_url else "image"


def parse_items(account: str, feed: Mapping[str, object]) -> list[Post]:
    items = feed.get("items")
    if not isinstance(items, list):
        raise ValueError("RSSHub feed has no items list")
    posts = []
    for item in items:
        match = VIDEO_SRC_RE.search(item.get("content_html") or "")
        posts.append(
            Post(
                account=account,
                id=str(item["id"]),
                url=item["url"],
                published=datetime.fromisoformat(item["date_published"]).astimezone(UTC),
                caption=item.get("summary") or "",
                video_url=html.unescape(match.group(1)) if match else None,
            )
        )
    return sorted(posts, key=lambda p: p.published, reverse=True)


def fetch_posts(client: httpx.Client, rsshub_url: str, account: str) -> list[Post]:
    response = client.get(f"{rsshub_url}/instagram/user/{account}", params={"format": "json"})
    response.raise_for_status()
    return parse_items(account, response.json())
