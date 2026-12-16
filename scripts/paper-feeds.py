#!/usr/bin/env python3
"""Collect recent article URLs from configured RSS / Atom feeds.

Reads `rss_feeds` from config.json, filters out articles older than `max_age_days`
and URLs already seen/stored/queued, and writes candidate metadata to:
  <data_dir>/candidates.json

If `curate_command` is empty (and --candidates-only is not set), the collected URLs
are also appended directly to <data_dir>/queue.txt so the build script fetches them.
When `curate_command` is configured, candidates.json serves as the input for your
curation hook (see curate.example.ps1).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import feedparser
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paper_config import CFG, load, slugify, write_atomic_json  # noqa: E402

FEED_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)


def strip_html(text: str, max_chars: int = 300) -> str:
    clean = re.sub(r"<[^>]+>", " ", text or "")
    clean = re.sub(r"\s+", " ", clean).strip()
    if len(clean) > max_chars:
        return clean[: max_chars - 1].rstrip() + "\u2026"
    return clean


def load_seen_urls(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return set()
    if isinstance(data, list):
        return {str(u) for u in data}
    if isinstance(data, dict):
        urls = data.get("urls", data)
        if isinstance(urls, dict):
            return set(urls.keys())
        if isinstance(urls, list):
            return {str(u) for u in urls}
    return set()


def read_url_list(path: Path) -> list[str]:
    if not path.exists():
        return []
    seen, out = set(), []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        item = line.strip()
        if item and not item.startswith("#") and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def append_urls(path: Path, urls: list[str]) -> int:
    if not urls:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        handle.seek(0)
        existing = handle.read()
        if existing and not existing.endswith("\n"):
            handle.write("\n")
        handle.write("".join(f"{url}\n" for url in urls))
    return len(urls)


def normalize_feed_spec(spec: Any, default_max: int) -> tuple[str, str, int, str]:
    if isinstance(spec, str):
        url = spec.strip()
        name = urlparse(url).netloc.replace("www.", "") or url
        return url, name, default_max, ""
    if isinstance(spec, dict):
        url = str(spec.get("url", "")).strip()
        name = str(spec.get("name") or urlparse(url).netloc.replace("www.", "") or url)
        max_items = int(spec.get("max_items", default_max))
        pillar = str(spec.get("pillar") or "").strip()
        return url, name, max_items, pillar
    raise ValueError(f"Unsupported feed entry: {spec!r}")


def parse_entry_date(entry: Any) -> str | None:
    for field in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = entry.get(field)
        if parsed and len(parsed) >= 3:
            try:
                return date(parsed[0], parsed[1], parsed[2]).isoformat()
            except ValueError:
                continue
    return None


def default_fetch_feed(url: str, timeout: int = 20) -> bytes:
    candidate_path = Path(url)
    if candidate_path.exists() and candidate_path.is_file():
        return candidate_path.read_bytes()
    response = requests.get(
        url,
        timeout=timeout,
        headers={
            "User-Agent": FEED_USER_AGENT,
            "Accept": "application/rss+xml,application/atom+xml,application/xml,text/xml,*/*;q=0.8",
        },
    )
    response.raise_for_status()
    return response.content


def collect_feed_entries(
    feeds: list[Any],
    *,
    max_age_days: int = 7,
    max_per_feed: int = 5,
    max_feed_items: int = 20,
    seen_urls: set[str] | None = None,
    articles_dir: Path | None = None,
    queued_urls: set[str] | None = None,
    today_date: date | None = None,
    fetcher: Callable[[str], bytes | str] = default_fetch_feed,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fetch and filter RSS/Atom entries across all configured feeds.

    Returns (candidates, errors).
    """
    today_date = today_date or date.today()
    cutoff = (today_date - timedelta(days=max_age_days)).isoformat()
    known = set(seen_urls or set()) | set(queued_urls or set())
    candidates: list[dict[str, Any]] = []
    errors: list[str] = []

    for spec in feeds:
        try:
            url, default_name, per_feed_limit, pillar = normalize_feed_spec(spec, max_per_feed)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if not url:
            continue

        try:
            raw = fetcher(url)
            parsed = feedparser.parse(raw)
        except Exception as exc:
            errors.append(f"{default_name}: {exc}")
            continue

        feed_title = (parsed.feed.get("title") if getattr(parsed, "feed", None) else None) or default_name
        if not parsed.entries and getattr(parsed, "bozo", False):
            errors.append(f"{feed_title}: {getattr(parsed, 'bozo_exception', 'parse error')}")
            continue

        kept_for_feed = 0
        for entry in parsed.entries:
            if per_feed_limit > 0 and kept_for_feed >= per_feed_limit:
                break
            link = (entry.get("link") or "").strip()
            if not link or not (link.startswith("http://") or link.startswith("https://")):
                continue
            # Generic filter: skip dedicated video pages (e.g. /video/, /videos/).
            if re.search(r"/videos?(?:/|$)", urlparse(link).path, re.I):
                continue
            if link in known:
                continue
            if articles_dir and (articles_dir / f"{slugify(link)}.json").exists():
                continue

            pub_date = parse_entry_date(entry)
            if pub_date and pub_date < cutoff:
                continue

            title = strip_html(entry.get("title") or link, max_chars=200)
            summary_raw = entry.get("summary") or entry.get("description") or ""
            # Capture full RSS content HTML when substantial (generic fallback if site returns 403).
            rss_content = ""
            content_list = entry.get("content")
            if isinstance(content_list, list) and content_list:
                rss_content = str(content_list[0].get("value") or "")
            elif len(summary_raw) >= 1200:
                rss_content = str(summary_raw)

            item_doc: dict[str, Any] = {
                "url": link,
                "title": title,
                "feed": str(feed_title),
                "pillar": pillar,
                "published": pub_date or "",
                "summary": strip_html(summary_raw, max_chars=300),
            }
            if len(rss_content) >= 1200:
                item_doc["content_html"] = rss_content[:200000]
            candidates.append(item_doc)
            known.add(link)
            kept_for_feed += 1

    candidates.sort(key=lambda item: item.get("published") or "", reverse=True)
    if max_feed_items > 0:
        candidates = candidates[:max_feed_items]
    return candidates, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", type=Path, help="path to config.json")
    parser.add_argument("--data-dir", type=Path, help="override data_dir")
    parser.add_argument(
        "--feed-file",
        action="append",
        dest="feed_files",
        help="read RSS/Atom XML from local file(s) instead of config rss_feeds",
    )
    parser.add_argument(
        "--candidates-only",
        action="store_true",
        help="write candidates.json only; do not append URLs to queue.txt",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show collected entries without writing candidates.json or queue.txt",
    )
    args = parser.parse_args(argv)

    cfg = load(args.config) if args.config else dict(CFG)
    data_dir = (args.data_dir or Path(cfg["data_dir"])).expanduser()
    feeds = list(args.feed_files) if args.feed_files else list(cfg.get("rss_feeds") or [])

    if not feeds:
        print("No rss_feeds configured; nothing to collect.")
        return 0

    queue_path = data_dir / "queue.txt"
    articles_dir = data_dir / "articles"
    seen_path = data_dir / "seen_urls.json"
    candidates_path = data_dir / "candidates.json"

    candidates, errors = collect_feed_entries(
        feeds,
        max_age_days=int(cfg.get("max_age_days", 7)),
        max_per_feed=int(cfg.get("max_per_feed", 5)),
        max_feed_items=int(cfg.get("max_feed_items", 20)),
        seen_urls=load_seen_urls(seen_path),
        articles_dir=articles_dir,
        queued_urls=set(read_url_list(queue_path)),
    )

    for err in errors:
        print(f"feed warning: {err}", file=sys.stderr)

    if args.dry_run:
        for item in candidates:
            pub = item["published"] or "unknown"
            print(f"[{pub}] ({item['feed']}) {item['title']} -> {item['url']}")
        print(f"dry-run: {len(candidates)} candidate(s) from {len(feeds)} feed(s)")
        return 0

    doc = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "count": len(candidates),
        "candidates": candidates,
    }
    write_atomic_json(candidates_path, doc)

    has_curate = bool(cfg.get("curation_enabled", False)) or bool(str(cfg.get("curate_command") or "").strip())
    queued = 0
    if not args.candidates_only and not has_curate:
        queued = append_urls(queue_path, [c["url"] for c in candidates])

    mode = "candidates only (curation enabled)" if (args.candidates_only or has_curate) else f"queued {queued}"
    print(f"collected {len(candidates)} candidate(s) from {len(feeds)} feed(s) -> {candidates_path} ({mode})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
