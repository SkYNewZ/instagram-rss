from collections.abc import Sequence
from email.utils import format_datetime
from html import escape
from pathlib import Path
from xml.etree import ElementTree as ET

from instagram_rss.store import Entry

DC = "http://purl.org/dc/elements/1.1/"
ET.register_namespace("dc", DC)


def describe(entry: Entry) -> str:
    bullets = "".join(f"<li>{escape(b, quote=False)}</li>" for b in entry.summary.bullets)
    return f'<ul>{bullets}</ul><p><a href="{escape(entry.url)}">@{escape(entry.account)} on Instagram</a></p>'


def render_rss(title: str, link: str, description: str, entries: Sequence[Entry]) -> bytes:
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = title
    ET.SubElement(channel, "link").text = link
    ET.SubElement(channel, "description").text = description
    for entry in entries:
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = entry.summary.title
        ET.SubElement(item, "link").text = entry.url
        ET.SubElement(item, "guid", isPermaLink="false").text = f"instagram:{entry.id}"
        ET.SubElement(item, "pubDate").text = format_datetime(entry.published)
        ET.SubElement(item, f"{{{DC}}}creator").text = entry.account
        for tag in entry.summary.tags:
            ET.SubElement(item, "category").text = tag
        ET.SubElement(item, "description").text = describe(entry)
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)


def write_atomic(path: Path, content: bytes) -> None:
    if path.exists() and path.read_bytes() == content:
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(content)
    tmp.replace(path)
